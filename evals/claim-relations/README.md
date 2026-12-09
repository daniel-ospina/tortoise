# `claim-relations` — conflict, replacement, or nothing

**Question:** given two statements from one business conversation, what should be
recorded between them?

**Why it is not "do they contradict".** The three answers are three different
relations, and conflating them is what produced ~50 fabricated contradictions on a
corpus that declares two (#14910/#14924). A *state change* is not a contradiction
(logic contradicts; state supersedes), and two options that could both happen are not
a contradiction at all.

## The decision model these labels encode

| leg | decides |
|---|---|
| arithmetic over typed quantities + a declared rule | a conflict, alone — 60 % + 70 % of one budget, 20 seats against 25 people |
| the mechanical band's restatement / localised-refutation test | a stated denial, and (correctly) a restatement as NO relation |
| a change word ("now", "moved", "no longer", "switched") with one standing source | a **replacement** instead of a contradiction |
| the closed-choice rung (`decider`, e.g. Jev over the three NLI labels) | everything the band cannot settle |
| the ATTRIBUTION leg (`#15646`, decided with NO model and BEFORE any rung) | what each claim is ABOUT: a hedge asserts nothing, a report of a source's content cannot be contradicted by the world, two records disagreeing about one slot IS a conflict |
| the escalation rung (`escalate`, the caller's own chat model) | **two armable shapes**: with the decider armed too (`jev+llm`), only what the closed-choice rung declines; `TORTOISE_S3_DISPATCH_ESCALATE=1` ALONE (`llm-escalate`), every pair the band cannot settle — no decider exists, so nothing is declined first |
| nothing answers | `held` — reported, never guessed, writes nothing |

Hard guards, in code and never in a prompt:

- **Options never conflict.** "We could go with A" and "we could go with B" are two
  possibilities. A pick-one rule must be *stated*; it is never inferred from "could".
- **Different authors never replace.** Two sources disagreeing is a conflict, however
  the dates fall and however good the sources are.
- **A *taste* is not a hedge.** A *taste* is different — see the owner ruling below: an
  opinion of quality is an encoded requirement, so "elegant" and "cluttered" about the
  same design IS a disagreement the product records. The other half of that guard —
  **hedges and reports of what a source said → `nothing`** — is now IN the shipped path
  as the attribution leg (`#15646`); see "The ATTRIBUTION leg" below for what it decides
  and the two false alarms it leaves.

## Bands

| band | meaning | what a failure means |
|---|---|---|
| `clear` | a careful reader agrees | abstaining is *under-deciding* |
| `subtle` | genuinely arguable — taste, hedges, reported speech, vagueness, gradable words, different periods or units | asserting is the failure |
| `trap` | high surface overlap, no relation | asserting is the failure |
| `serendipity` | no shared wording; only a shared thing plus a limit makes them impossible together | abstaining loses the product's value |

## Mechanisms — one harness, N paths (#15629)

The runner drives the **production decision path**: every case builds the capture's
own batch shape, the candidate pairs are built by the capture's own generator set
(`connection_dispatch.nand_candidates` — `shared_constraint` → `shared_question` →
the rest, NOT `question_scope` alone, which is only generator 2), and the pairs go
through `connection_dispatch.triage_pairs` (mechanical band → `decider` →
`escalate` → `held`). The mechanism is a PARAMETER, so an alternative path is a
flag, never an edit to the eval:

⛔ **A case the generators form NO pair for asserts nothing, and the run reports that
as *no verdict* — neither `held` nor `neutral`.** `nothing-001` is that case on this
corpus, and the reason is specific: it is **the same claim twice**
(`a == b == "The dashboard is an alerting surface."`, `why: "the same claim twice"`),
so `nand_candidates` refuses the pair at its content-duplicate skip (`TWO ROWS CARRYING
ONE SENTENCE ARE NOT A PAIR — #14978 review F4`) before triage is ever asked. That is
the right answer for a `want: nothing` case and it is reported as such rather than
counted as a mechanism win; every case that wants a relation DOES get a pair, and
`tests/test_15629_eval_mechanism_param.py` reds if one ever stops doing so. ⛔ An
earlier cut of this paragraph attributed it to "shares no identity and no declared
constraint" — wrong, and worth naming because the repair that wording invites
("supply an identity") is exactly the shape that once wrote a node NAND-ed with
itself.

```bash
python3 evals/claim-relations/run.py                       # --mechanism none: no model, no key
python3 evals/claim-relations/run.py --mechanism jev       # Jev as the closed-choice rung
python3 evals/claim-relations/run.py --mechanism llm       # the chat model, SAME slot (3 rounds)
python3 evals/claim-relations/run.py --mechanism llm-escalate  # the chat model, escalate slot (1 call)
python3 evals/claim-relations/run.py --mechanism jev+llm   # Jev, then the chat model as escalate
python3 evals/claim-relations/run.py --all                 # the five-row table
```

`--with-model` is kept as an alias for `--mechanism jev`. A mechanism whose
credential does not resolve EXITS NON-ZERO and says which variable to set: both
rungs fail CLOSED on a missing key (they return "no answer"), so without that
refusal a keyless run would reprint the no-model baseline under a model's name.

⛔ **`llm` and `llm-escalate` are different sights of the same model, and the
difference is the one an operator arming the capture needs.** `llm` puts it in the
DECIDER slot, where the ladder asks 3 times and requires 2-of-3 agreement;
`llm-escalate` puts it in the ESCALATE slot, which asks ONCE — the shape
`TORTOISE_S3_DISPATCH_ESCALATE=1` alone actually arms on a capture. Measuring only
the first would describe a mechanism nobody can arm.

⛔ **WHICH ROW TO QUOTE, because the two flags give two profiles.**
`TORTOISE_S3_DISPATCH_ESCALATE=1` alone → the `llm-escalate` row (24 calls). **Both**
flags → the `jev+llm` row, and Jev answers every pair, so the escalation rung is never
consulted: what runs is Jev, i.e. the `jev` row (72 calls). ⚠️ Before `#15646` those two
profiles had DIFFERENT false alarms (`report-001` only on the decider rung), which is
why the report half of the guard was once attributed to Jev rather than to the escalate
rung. That distinction is now MOOT for this corpus: every armed row records the same two
false alarms, both aesthetic, and no row records a report. Read the row for the
configuration you are arming; do not inherit the pre-`#15646` reading of it.

⚠️ **A credential that is PRESENT but cannot succeed is refused too, not scored.**
The variable check is necessary and not sufficient: an expired or scope-limited key, a
provider outage, or a key that cannot serve the resolved model family all pass it and
then fail CLOSED into "no answer", which reads exactly like a model that declined.
Attempts are counted separately from successes and a rung that was asked and never
answered raises `MechanismUnavailable` (non-zero, with the transport error) instead of
printing the no-model baseline under the model's name.

## Measured (this is the shipped code, not a prototype)

```text
mechanism     caught  replaced  false alarm  held  calls   cost USD  cost src   wall
none          11/16      3/3        0/32      24      0          -      free  0.4-2 s
jev           15/16      3/3        2/32       0     72          -  unpriced   18-25 s
llm           14/16      3/3        2/32       0     72    0.00148    priced   55-140 s
llm-escalate  14/16      3/3        2/32       0     24    0.00049    priced   19-49 s
jev+llm       15/16      3/3        2/32       0     72          -  unpriced   19-24 s
```

⚠️ **The two chat-model rows move by ±1 CASE between runs** (measured after `#15646`:
`llm` 14/16 in every run, `llm-escalate` 11/16 and 13/16 across the corpora, false
alarms 2/32 in all; the provider is not deterministic at temperature 0, and the escalate
rung asks ONCE with no 2-of-3 vote). Quote the range, never one digit as if it were a
fixed property.
**`none`, `jev` and `jev+llm` were identical in every run** (11/16, 15/16, 15/16).
⛔ **The WALL CLOCK is a range for the same reason and a wider one** — the same `llm`
COMMAND measured 55 s and 140 s across runs on this box without any code change, so the
column above
gives the range across runs rather than a single figure that reads as a property of the
mechanism. The CALL COUNTS and the INPUT-token counts were identical in every run, and
the priced cost rounds to the same figure at 5 dp — quote those. ⛔ The COMPLETION-token
count is NOT fixed: it moves by a few units between runs (measured on the pre-`#15646`
corpus, `llm` 137, 139, 141, 141, 143 out for a fixed 12,501 in), which is why the
per-pair figure below quotes
it as a small range rather than a constant. At this head the `llm` row measured
10,335 in / 116 out once; treat the completion half as approximate.

⛔ **These numbers REPLACE the ones this file carried before `#15629`, and the
reason is the issue: the old harness called its own controller.** It ran
`check_pair` plus a private Jev question and never touched the mechanical band, the
closed-choice rung's 3-round rule or the escalation rung. Its `deterministic 31/41`
and its `+ rung 38/41` measured a LOOKALIKE of the product — which is also why it
reported "no model catches 0 of 11": the product's mechanical band catches FIVE of
them with no model at all (a stated denial, the arithmetic leg) and the state leg
catches all three replacements. ⛔ `#15646` moved the catch count again, and the reason
is the same discipline one layer further out: the ATTRIBUTION leg decides five of the
sixteen conflict-labelled pairs the band could not, so the no-model path now catches
ELEVEN of sixteen.

The columns, so they cannot be read as more than they are:

- **caught** — a `want: conflict` case recorded as a contradiction or as an
  incompatibility the numbers proved; **replaced** — a `want: replace` case
  recorded as a supersession; **false alarm** — a `want: nothing` case that wrote
  anything (contradiction, constraint or supersession). The two failures are
  counted apart and never averaged.
- **held** — the mechanical band could not decide AND no rung answered. Holding
  writes nothing, which is correct-but-uninformative on a `want: nothing` case and
  a MISS on the others.
- **cost** — `reported` is the vendor's own charge; `priced` is this repo's
  `token_rates` row applied to the MEASURED tokens, because the DeepSeek-direct
  route reports no charge. Jev reports TOKENS, not money (31,752 input tokens for
  72 calls across 24 pairs), so its cost is left unpriced rather than invented.
- **the per-capture figure**: 24 ambiguous pairs cost 72 calls (3 rounds each) — 31,752
  Jev input tokens, or for the chat model 10,335 in / 116 out and `$0.001479` priced. The
  WALL CLOCK varies by tens of seconds, not a few — the `llm` row above spans 55-140 s on
  this box with no code change — and the COMPLETION-token count by a few units between
  runs; `calls` and the INPUT-token counts did not move.
  Per ambiguous pair that is 1,323 Jev input tokens or 431 in / 5 out chat-model
  tokens — measured **$0.0000616/pair** for the chat model at the priced row
  (`0.001479 / 24`) — and for
  Jev a token count rather than a price.
  - **The escalate rung is a third of that**, and it is the shape the capture flag
    arms: 24 pairs → 24 calls, 3,445 in / 40 out tokens, `$0.000494` priced =
    `$0.0000206` per pair. Ten ambiguous pairs cost about **$0.0006** with the
    3-round decider and **$0.0002** with the single-shot escalate.

⚠️ **`jev+llm` is IDENTICAL to `jev` on this corpus, and the reason is structural,
not a missing wire:** Jev answered every pair that reached it, so the escalation
rung was never consulted. The escalate slot only matters where the closed-choice
rung DECLINES (3 rounds without 2-of-3 agreement), which the corpus does not
provoke. That is the honest reading of the row — do not read it as "escalation
adds nothing".

⚠️ **The one contradiction NO mechanism can catch here is `conflict-003`** ("vendor
A is cheaper than B" / "vendor B is cheaper than A"): the mechanical band's
restatement test compares the two answers as SETS, so the reversal is invisible and
the pair is decided `neutral` before any rung is asked. This is the mechanical
band's own documented limit ("answers that merely differ are not decided here") and
the eval now shows what it costs. Changing it is a separate decision, not this
eval's to make.

⛔ **The corpus GAINED a case (#14978 review round 4, finding 4), so figures are
stated rather than carried.** `conflict-041` is the
only case a declared `sumBound` can decide on its own: 40 % + 30 % of one budget is
UNDER the implicit 100 %, so the pack's tighter 50 % ceiling is what makes the pair
impossible. Before it, disabling `_declared_verdict` entirely left every declared
`sumBound` case green — the evidence artifact could not see the leg it ships.
⚠️ One serendipity case abstains **honestly** with no model: *"Sam is head of sales and
works full time"* / *"Sam is head of engineering and works full time"* is a cardinality
question (`singleOwner`), which the mechanical legs do not answer. The rung answers it.

What the figures say about the DECISION STEP, as against the legs around it:

- **The no-model path is not empty.** It catches 11 of 16 conflicts (a stated denial,
the arithmetic leg, and the five report pairs the attribution leg decides) and all 3
replacements, and it never writes a false alarm. That is
the band `#14924`'s audit said was absent from real captures — the absence was the
FLAG, not a missing capability.
- **One mechanism-agnostic reference point is still the eval's to record, not to fix.**
  `conflict-003` ("vendor A is cheaper than B" / "vendor B is cheaper than A") is
  pre-empted by the mechanical band's set-equality restatement test, so NO rung is ever
  asked, under every mechanism.
- ✅ **The ATTRIBUTION leg decides the hedge/report class, with no model and before any
  rung (`#15646`).** It types each claim — a hedge asserts nothing; a statement whose
  subject is a source and whose predicate is REPORTED CONTENT is a claim about THAT
  source's content, carrying the source's identity — and then decides:

  | pair | verdict | why |
  |---|---|---|
  | report vs direct claim (`report-001`, `report-005`) | `nothing` | the world cannot contradict what a source said |
  | two VOICES disagreeing (`report-004`, `report-011`) | `nothing` | both reports can be true; a person is not a record — and a record NOUN governed by a possessive owner (`Alice's report`, `the manager's statement`) is that owner's account, so it is a voice too |
  | one source contradicting itself (`report-003`) | `conflict` | one source, one slot, two values |
  | two authoritative RECORDS (`report-002`, `report-007`, `report-009`, `report-010`) | `conflict` | the `#14924` ruling: two sources disagreeing is a conflict, never a replacement — even when the later one says "now" |
  | a swapped ATTRIBUTE, not a value (`report-008`) | `nothing` | "effective" and "safe" can both hold; a value must be TYPED (a quantity, a proper noun, or a resolved identity) |

  ⛔ `report-006` (`"The lease says the office is in Lisbon."` / `"… the office is not in
  Lisbon."`) is NOT one of this leg's rows: the LOCALISED-REFUTATION band decides it before
  the leg is reached — `rung=scope` with the guard ON and OFF, measured — so it demonstrates
  the band's authority staying intact, not a catch this leg makes. The leg's own DENIAL arm
  is pinned by a same-source denial the band cannot localise, i.e. one whose FRAMES differ:
  `"The lease says the office is in Lisbon."` / `"According to the lease, the office is not
  in Lisbon."` → `conflict`, `rung=attribution`, asserted in
  `tests/test_14924_nand_constraint.py`.

  The measured effect on this corpus, per mechanism (before → after, the guard being the
  only behavioural delta): `none` 6→**11** caught, `jev` 12→**15**, `llm` 11→**14**,
  `llm-escalate` 11→**14**, `jev+llm` 11→**15**; false alarms `jev` 8→**2**, `llm` 5→**2**,
  `llm-escalate` 5→**2**, `jev+llm` 8→**2**, `none` 0→0. Model calls also fall — `jev`
  114→**72**, `llm` 114→**72**, `llm-escalate` 38→**24** — because a pair the leg decides is
  never asked.
  ⛔ **The remaining two false alarms are the aesthetic pairs**, and they are correct
  under the owner ruling below; the attribution leg does not touch them, and neither does
  any mechanism. ⚠️ Known residuals of the leg, stated rather than discovered later. MOST are
  in the SAFE direction (a miss, never a write) — the ones that are NOT are marked ⛔ as
  WRITE-direction, and every one of them is PRE-EXISTING band/value behaviour (named here,
  fixed or filed elsewhere, never claimed as this leg's):
  a MULTI-token value (`third floor` /
  `second floor`) shifts the clause around the value and abstains; a **lower-case** value is
  not typed as a proper noun, so an all-lower-case transcript (ASR output) of `report-002`'s
  pair abstains; a source named only in a postposed clause (`…, Alice said`) is not typed,
  and `_MAIN_CLAUSE_GUARD` refuses a predicate sitting in a SUBORDINATE clause; `may` is not
  a hedge word because it is also the month; and the hedge read is LEXICAL and reads the
  WHOLE statement, reported content included — deliberately, because a modal inside a report
  is the source's ◇ and ◇P / ◇¬P can both be true. The cost is a MISS: a denial spelled
  with a MODAL abstains AT THE LEG — `"the report says the vendor could deliver on Friday"` /
  `"according to the report, the vendor could not deliver on Friday"` is `neutral` because
  `could` hedges it, and the same pair without a hedge word is a `contradiction` that writes
  (measured; the pair must differ in FRAME, or the band decides it first and the abstention
  never happens). Reading only the claim's own frame
  was tried and
  reverted — it wrote a NAND for the differently-framed pair `"the forecast says the fund
  might return 6%"` / `"according to the forecast, the fund might not return 6%"` (measured;
  the pair must differ in FRAME, because with one frame on both sides the band decides it
  first). ⛔ **The band comes FIRST, and that bounds this arm:** a pair the
  LOCALISED-REFUTATION band can decide never reaches the leg, so a same-FRAME modal pair
  (`"the price might not be 100"` / `"the price might be 100"`) is recorded as a
  `contradiction` at `rung=scope` — pre-existing band behaviour, named here rather than
  claimed as fixed by this leg. ⛔ **The same-string assumption**, also pre-existing: two
  reports whose OWNER sits outside the source phrase share one identity
  (`in Alice's case the quarterly report says …` / `in Bob's case …` → both `quarterly
  report`), so they read as one source contradicting itself and write — a WRITE-direction
  residual of the same-source arm, not of the possessive rule. ⚠️ One more, pre-existing and quoting-independent: the noun
  list carries some record nouns only in the SINGULAR (`record`, `lease`, `statement`), so a
  plural spelling (`the 2024 records say …`) is typed `voice` and the pair abstains — a MISS,
  not a write, and not decided by the possessive rule. ⚠️ And the CLASS is read from the
  phrase's HEAD, so a record noun acting as a MODIFIER is a MISS too: `the 2024 lease renewal
  terms say …` reads `renewal terms` as the head and abstains. That rule is what stops the
  opposite error — `the report Alice saw` is a clause fragment whose FIRST word is a record
  noun, and reading any word of the phrase minted a NAND between two people's statements
  (measured). A MISS is the side this leg chooses. ⚠️ And `_value_kind` types any CAPITALISED
  token as a value, so the swapped-ATTRIBUTE pair (`report-008`) writes once the capture is
  upper- or title-cased (`THE REPORT SAYS THE DRUG IS EFFECTIVE.` / `… SAFE.` →
  `contradiction`) — PRE-EXISTING, not this leg's fold, and filed rather than fixed here.

⚠️ **Two of the false alarms are LABEL questions, not mechanism errors.**
"The service is fast" vs "the service is slow" and "the design is elegant" vs "the
design is cluttered" are recorded as conflicts. The owner ruling — relayed onto #14924 as
[comment 7364246808](https://github.com/daniel-ospina/tortoise/issues/14924#issuecomment-7364246808) and its
[boundary correction 7364569946](https://github.com/daniel-ospina/tortoise/issues/14924#issuecomment-7364569946),
not left in a chat — is that aesthetic judgements are *encoded requirements*: subjective,
and still critical for a founder handing autonomy to agents. Under that reading these two
are **correct**, so Jev reads **15 caught, 2 wrong of 51** rather than 15 caught, 4 wrong.
They are now the ONLY false alarms any mechanism records on this corpus.

⛔ **The ruling's boundary, carried here so a lane applying the guard cannot over-extend
it:** it does **not** reach hedges, reports of what someone said, or vague-vs-precise
pairs — those stay `nothing` — and it does **not** license a stock-phrase list. It changes
what counts as CORRECT in this eval, and only for judgements of quality: specifically
`subjective-003` ("fast" / "slow") and `subjective-004` ("elegant" / "cluttered"). The
other two `subjective-*` cases are unchanged — `subjective-002` is a fact against a taste
and remains `nothing`. The labels have been left as written rather than quietly
edited to match the mechanism; changing them is a decision, and it is recorded here.

⛔ **A guard bug, not a model bug, hid the quantifier case in the OLD harness — and
⛔ measuring the real path shows the shipped one does NOT close it either.** For
*"all vendors on the list are cheap"* / *"vendor A is not cheap"* (`conflict-004`) the
decider answers `act: "denies"` — correctly — and the controller then returned `nothing`
because a same-topic signal was read as a different-thing signal. A DENIAL is a denial
whatever the granularity. ⛔ **The production path does not solve this pair, and the run
is the evidence:** under `--mechanism none` it is `held` (`verdict: "held"`,
`rung: "held"`) — one of the five misses, NOT one of the 9 catches — and under
`--mechanism llm` the closed-choice slot answers `neutral`, which is also a miss. So the
granularity bug was real and the shipped band has the same blind spot on this pair,
which is exactly what measuring the real path was for. An earlier cut of this paragraph
claimed the band decided it with no model at all; that reading was wrong, and it is
corrected here rather than deleted because a reader re-deriving this file will assume it.

## `source_of_truth`

Per item, in its `why`. Collectively: the owner ruling and the correction comment on
issue `#14924` (logic contradicts, state supersedes; a replacement needs standing; two
sources never replace each other), and the standard three-way attack distinction used
by the argument-structure work (rebut / undercut / undermine).
