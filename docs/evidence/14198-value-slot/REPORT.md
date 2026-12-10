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
  predicate's pole is the value that changed.
* **`substitution`** — `_frame_and_content` is identical (same frame tokens at
  the same offsets, same content arity at the same offsets), the **subject**
  token is unchanged, the differing tokens sit in **one slot, which is ONE
  content token** (every position rule admits only one token of the claim, and
  `len(offsets) != 1` refuses the rest — there is no contiguity scan and no
  multi-token slot), they are two
  values of **one DECLARED vocabulary** — `_VALUE_POLES` (state and outcome
  **complement pairs**), `_DEPLOY_TARGETS` **as a prepositional object**, or
  `_UNIT_WORDS` **beside a numeral** — every differing token is **exclusive to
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
**11/11 positives `UPDATE`, 76/76 negatives `ADD`, `fold=refused` on all 87
pairs**. Every negative is a refusal the ladder makes, and every positive is a
closure — no row is asserted only at the predicate.

| pair | decision | slot | identity (unchanged) | fold |
|---|---|---|---|---|
| numeric / date / bare count | UPDATE | — | `{}` | refused |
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
| **two slots** | "we ship red parcels on fridays" / "… blue parcels on mondays" | two changes in two slots, not one value |
| **two slots** | "the turbine spins fast in winter" / "… slow in summer" | two changes in two slots |
| **two slots** | "the cache is enabled and the queue is enabled" / "… disabled …" | the same declared pair twice — refused by the one-slot bound, and by `_one_declared_value` behind it (NOT the exchange guard: `only_a`/`only_b` are non-empty) |
| exchange | "3 crates to 2 stores" / "3 stores to 2 crates" | a token both sides carry is an exchange (#5131) — now refused by the vocabulary guard first |
| exchange | "we ship in 30 days to 30 weeks" / "… in 30 weeks to 30 days" | the exchange guard's own carrier |
| spelling | "re-sign" / "resign", "co-op" / "coop" | one word, two spellings — the hyphen is the meaning |
| spelling | "we deploy to pre-prod" / "we deploy to preprod" | the spelling guard's own carrier: one deploy target in two spellings |
| subject | "30 days is the retention window" / "30 weeks is the retention window" | the subject guard's own carrier: the first content token IS the value |
| subject | "passed builds are promoted" / "failed builds are promoted" | the carrier it REPLACED — still a true negative, refused by the predicate rule first |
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

| mutation | the carrier it reddens (measured once, at a named head) | observed |
|---|---|---|
| delete the SUBJECT guard | `30 days is the retention window` / `30 weeks is …` | becomes `substitution` |
| delete the EXCHANGE (`only_a`/`only_b`) guard | `we ship in 30 days to 30 weeks` / `… reversed` | becomes `substitution` |
| delete the `_canon_token` spelling guard | `we deploy to pre-prod` / `we deploy to preprod` | becomes `substitution` |
| delete the PREPOSITION requirement | `we ship via staging` / `we ship via production` | becomes `substitution` |
| delete the CONTRASTIVE-coordinator rule | `… but antarctica` / `… but not antarctica` | becomes `negation` |
| delete the NEGATOR-OCCURRENCE rule | `the cache is required` / `… is not not required` | becomes `negation` |
| delete the numeral-quantifier test | `we saw 3 deploys to staging` / `… production` | becomes `substitution` |
| delete the forced `value_differs` | `negation` positive | back to `ADD` |
| delete the TIME-TAIL rule | `the store is open at 6` / `… closed at 6` | becomes `substitution` |
| delete the UNIT not-followed rule | `the city's 10 km race` / `… 10 mi …` | becomes `substitution` |
| delete the UNIT-FAMILY check | `the commute is 10 min` / `… 10 km` and `30 min` / `30 minutes` | become `substitution` |
| delete the POLARITY arm | the negation positive, and the end-to-end closure | `ADD` / no supersession |
| drop the `identity - explains` subtraction | the negation, state and substitution positives | become `ADD` |
| delete the DEPLOY template (`content_count == 3`) | every deploy-noun row: `all deploys …`, `deploys … are green`, `the team's deploys …`, `we ran a deploy …`, `shipping …` | become `substitution` |
| delete the DEPLOY-VERB cue | `the bug appears in staging`, `the error occurs in test`, `the job runs in staging` | become `substitution` |
| delete the NEGATOR-IN-A-SUBORDINATE-CLAUSE rule | `when` / `although` / `because` rows | become `negation` |
| delete the POLE predicate-position rule | every attributive and post-nominal pole row (`jira tracks the open issues`, `the students who were present …`, `the open questions …`) | become `substitution` |
| delete the REPORTED-SPEECH / quotation rule | `the report says the flag is on`, `the docs say the endpoint is enabled` | become `substitution` / `negation` |
| delete the `_one_declared_value` check | every attribute row except `the staging area is clean` and `the open questions were answered`, whose first content token differs | become `substitution` |

⛔ **THIS TABLE CITED COUNTS FOUR TIMES AND WAS WRONG THREE TIMES.** The counts
were a treadmill: the population moves every time a round adds a carrier, and a
row that two guards refuse cannot isolate either of them (a reviewer measured
three such rows). So the counts are GONE and the column is what the mutation
DOES — which is the property that matters and the only one that does not rot:

> **every rule has at least one carrier that stops being refused when that rule
> alone is removed, and the eight narrow guards redden exactly one row each.**

Each row above was observed by deleting or neutralising that one rule, running
the selection (`pytest -q --tb=no`), and restoring the file byte-identically
(`sha256` verified). A count is not claimed because a count is a fact about a
run, not about the guard — cite the run, not this table, if a number is needed.

⛔ **NOT EVERY REFUSAL IS A TABLE ROW, and the one-slot bound is the example.**
`if len(offsets) != 1: return False` has NO isolated carrier, and that is
MEASURED rather than assumed: neutralising it leaves the two-slot rows refused
(`the cache is enabled and the queue is enabled` / `… disabled …` still returns
`(None, frozenset())`), because `_one_declared_value` refuses them next: the
pair at content index 1 (`enabled`/`disabled`, a pole with content still after
it) belongs to NO vocabulary, while the pair at the LAST content index is a
declared pole pair — and `_one_declared_value` requires one vocabulary to
survive across EVERY pair, so the intersection is empty. `only_a`/`only_b` are
NON-empty there (`{'enabled'}` / `{'disabled'}`), so the EXCHANGE guard is not
the refuser; the red/blue and fast/slow rows differ in tokens no vocabulary
admits at all. That is why the mutation row for it is GONE rather
than re-pointed: a row whose "observed" column cannot be produced is not a
measurement.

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


⛔ **Three guards were DELETED rather than pinned, because nothing can reach
them.** `_MODAL_OPERATORS`, the pronoun check and the `_proper_nouns` check sit
behind the vocabulary guard, and no modal, pronoun or capitalised token is a
member of a declared vocabulary — so no input reaches them. Dead code in the one
arm that must be provably right is worse than no code. The rulings they carried
are not lost: a modal is not a value, a name is not a value, and the vocabulary
IS that statement (see `_value_classes_in`'s docstring). The measurement that
settled it is the mutation table's own: deleting all three changed no row.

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
   Vocabulary membership is case-sensitive and no declared member is a proper
   noun, so "owned by alice" / "owned by bob" (`_proper_nouns` only ever read
   capitalisation) and a capitalised token alike report no slot and stay two
   rivals. That is also why the enumerative name/pronoun/modal checks were
   deleted as unreachable: the vocabulary makes them dead, and dead code in the
   one arm that must be provably right is worse than no code.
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
   TEMPLATE rather than a list, because a list is the defect: `all deploys to
   staging`, `deploys to staging are green`, `the team's deploys to staging`,
   `shipping to staging is slow` and `we ran a deploy to staging` each defeated
   one more list entry (`#15678` review cycle 6), so the deploy arm now requires
   the claim's content to be exactly `<subject> <deploy verb> <target>`. Units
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
   needs a clause parse this arm does not have, so the guard refuses both. Also
   refused: "we ship everywhere, but we do not ship to antarctica" against
   "… but we ship to antarctica". Each shape is pinned as a negative so a later
   widening has to argue with the measurement.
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

   Every vocabulary is now scoped to the POSITION that makes it a value —
   LAST-content-token predicate position (no time in its tail, and no
   prepositional tail when a content token precedes it) for a pole, a
   three-content-token `<subject> <deploy verb> <target>` template for a
   target, an adjacent numeral with no following content for a unit OF THE SAME
   DIMENSION and a different magnitude, and a negator in the MAIN clause and
   outside reported speech. The attribute rows are pinned in
   `tests/test_14198_value_slot.py::test_a_different_attribute_in_one_frame_is_not_a_value`,
   the negator-position class in `NEGATION_SCOPE` and the cue classes in
   `POSITION`.

   ⚠️ **What that does NOT prove:** that the vocabularies are now complete or
   that no other coexisting-attribute pair exists. It proves the measured
   pairs — every row of the three parametrised lists — are refused, and four review cycles is the evidence for how
   much the unmeasured remainder should be trusted. A further widening is a
   claim that needs its own negative, and the honest residual is that a value
   vocabulary is a finite list deciding a semantic question — which is exactly
   what the recorded ruling says a lexical detector cannot do in general.
10. **The multi-word subject gap (`tortoise#15720`) is refused at this head, and
   the price of refusing it is item 5's price.** `tortoise#15720` was filed
   against `596fe3e6a1` because the subject guard compared ONE content token, so
   a shared modifier hid a changed head. Measured on this head, **both** of the
   issue's pairs and **both** adjacent-two-slot pairs its comment adds are
   refused (no slot):

   ```
   _value_slot('the regional manager approved the pricing plan',
               'the regional director approved the pricing plan')  -> (None, ...)
   _value_slot('Alice ate breakfast', 'Alice ate dinner')            -> (None, ...)
   _value_slot('the pipeline runs staging nightly',
               'the pipeline runs production weekly')                -> (None, ...)
   _value_slot('we ship blue crates east', 'we ship red boxes west')  -> (None, ...)
   ```

   The first two are the body's; the last two are the "contiguity is a PROXY"
   residual that the other line carried as open, and they are refused here too
   because a token that is not a declared value in an admitted position never
   reaches a slot at all. What closes the gap is therefore not a
   subject/predicate boundary — it is that neither
   `manager`/`director` nor `breakfast`/`dinner` is a declared value in ANY
   admitted position. The same mechanism is
   why `tortoise#15720`'s second acceptance half does NOT hold: an open-vocabulary
   substitution such as `'the color is red'` / `'the color is blue'` is refused
   as well (measured, same head). That is item 5's trade made concrete, and it is
   the fail-closed direction: a missed `UPDATE` leaves two rivals, where a false
   `CORRECTS` closes a claim that is still true and cannot be un-closed.
