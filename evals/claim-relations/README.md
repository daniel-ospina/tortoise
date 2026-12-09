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
| the escalation rung (`escalate`, the caller's own chat model) | **two armable shapes**: with the decider armed too (`jev+llm`), only what the closed-choice rung declines; `TORTOISE_S3_DISPATCH_ESCALATE=1` ALONE (`llm-escalate`), every pair the band cannot settle — no decider exists, so nothing is declined first |
| nothing answers | `held` — reported, never guessed, writes nothing |

Hard guards, in code and never in a prompt:

- **Options never conflict.** "We could go with A" and "we could go with B" are two
  possibilities. A pick-one rule must be *stated*; it is never inferred from "could".
- **Different authors never replace.** Two sources disagreeing is a conflict, however
  the dates fall and however good the sources are.
- **A *taste* is not a hedge.** A *taste* is different — see the owner ruling below: an
  opinion of quality is an encoded requirement, so "elegant" and "cluttered" about the
  same design IS a disagreement the product records. ⛔ **The hedge/report half of this
  guard is NOT in the shipped path**: it belonged to the lookalike this eval replaced,
  and the measured gap is recorded under "The production path applies NO hedge/report
  guard" below. Read this bullet as the taste rule that SHIPPED, never as "hedges and
  reports stay `nothing`" — the run says otherwise, and says it case by case.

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

⛔ **WHICH ROW TO QUOTE, because the two flags give two profiles and one of them
records reported speech.** `TORTOISE_S3_DISPATCH_ESCALATE=1` alone → the
`llm-escalate` row (30 calls, 3 false alarms, NO `report-001`). **Both** flags → the
`jev+llm` row, and Jev answers every pair, so the escalation rung is never consulted:
what runs is Jev, i.e. the `jev` row (87 calls, 4 false alarms, `report-001` IS recorded
as a contradiction). Read the row for the configuration you are arming — arming both
without the hedge/report guard inherits the second.

⚠️ **And the two shapes do NOT have the same false alarms.** `llm-escalate` has three
(both aesthetic pairs + `hedge-003`) and records **no** report; the `jev`/`jev+llm`
profile has four — the same three plus `report-001`. So the REPORT half of the missing
guard belongs to the decider rung, not to the escalate rung; do not attach it to
`TORTOISE_S3_DISPATCH_ESCALATE`.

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
none           5/11      8/8        0/35      37      0          -      free  0.2-2 s
jev            9/11      8/8        4/35       7     90          -  unpriced   20-26 s
llm            8/11      8/8        3/35       7     90    0.00186    priced   64-140 s
llm-escalate   9/11      8/8        3/35       7     30    0.00062    priced   21-49 s
jev+llm        9/11      8/8        4/35       7     90          -  unpriced   18-26 s
```

⛔ **THE CORPUS GREW FROM 41 TO 54 CASES IN `#15645`, so the columns are not comparable
with the table this file carried before it** — the thirteen new `continuity-0NN` cases
are the seven measured classes of the `#15630` guard plus a control, and they are the
only cases whose verdicts moved. Read the pair, not the rate:

| | before `#15645` | after |
|---|---|---|
| `none` | 5/11 caught, **3/3** replaced, 0/27 false alarms, 29 held | 5/11, **8/8**, 0/35, 37 held |
| `jev` | 9/11, **3/3**, 4/27, 0 held | 9/11, **8/8**, 4/35, 7 held |

The three cases that went from `held` to `supersedes` under BOTH mechanisms are the
REGRESSIONS the guard introduced: *"the battery is now sealed, and the housing is still
aluminium"*, *"support is now 4 hours and the price stays at $10"* and *"the distillery's
still now runs 500 litres an hour"*. The two cases that went from `supersedes` to a
refusal are the reported harm in its two spellings (*"hasn't changed"* / *"didn't change
in substance but now covers enterprise"*), and *"`no longer` 24 hours … it is now 8
hours"* is the fifth replacement — a declared marker that could never reach its leg
before. `held` rises only because the corpus grew by thirteen cases, twelve of which are
`want: nothing` and are held by the (correct) refusal.

⚠️ **The two chat-model rows move by ±1 CASE between runs** (measured: `llm` 8/11 and
9/11 across runs, `llm-escalate` 8/11 and 9/11, false alarms 3/35 in both; the provider
is not deterministic at temperature 0). Quote the range, never one digit as if it were
a fixed property. **`none` and `jev` were identical in every run** (5/11 and 9/11).
⛔ **The WALL CLOCK is a range for the same reason and a wider one** — the same `llm`
COMMAND measured 64 s and 140 s across runs on this box without any code change (a
later run read 113 s, inside that range), so the column above
gives the range across runs rather than a single figure that reads as a property of the
mechanism. The CALL COUNTS and the INPUT-token counts were identical in every run, and
the priced cost rounds to the same figure at 5 dp — quote those. ⛔ The COMPLETION-token
count is NOT fixed: it moves by a few units between runs (measured `llm`
12501 in / 137, 139, 141, 141, 143 out), which is why the per-pair figure below quotes
it as a small range rather than a constant.

⛔ **These numbers REPLACE the ones this file carried before `#15629`, and the
reason is the issue: the old harness called its own controller.** It ran
`check_pair` plus a private Jev question and never touched the mechanical band, the
closed-choice rung's 3-round rule or the escalation rung. Its `deterministic 31/41`
and its `+ rung 38/41` measured a LOOKALIKE of the product — which is also why it
reported "no model catches 0 of 11": the product's mechanical band catches FIVE of
them with no model at all (a stated denial, the arithmetic leg) and the state leg
catches all eight replacements.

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
  route reports no charge. Jev reports TOKENS, not money (38,385 input tokens for
  90 calls across 30 pairs), so its cost is left unpriced rather than invented.
- **the per-capture figure**: 30 ambiguous pairs cost 90 calls (3 rounds each; the WALL
  CLOCK varies by tens of seconds, not a few — the `llm` row above spans 64-140 s on
  this box with no code change, and a later run measured 113 s; the COMPLETION-token
  count varies by a few units — the same runs read `llm` 12,501 in / 137, 139, 141,
  141, 143 out. `calls` and `input_tokens` did not move: 87 / 12,501 on every run.
  ⛔ An earlier cut of this parenthetical said "wall clock varies by a few seconds …
  the counts do not", which understated the wall clock by ~25× and contradicted the
  range published 30 lines above: the same half-fix this bullet records for the
  token count had not been applied to the clock).
  Per ambiguous pair that is 1,323 Jev input tokens or 431 in / 5 out chat-model
  tokens — measured **$0.0000617/pair** for the chat model at the priced row
  (`0.001789 / 29`; the measured spend is 12,501 in / 139 out over 87 calls, which is
  `$0.0000206` per CALL — an earlier cut of this line published `$0.0000062`, a
  ten-fold understatement, corrected here) — and for
  Jev a token count rather than a price.
  - **The escalate rung is a third of that**, and it is the shape the capture flag
    arms: 30 pairs → 30 calls, 4,323 in / 50 out tokens, `$0.000619` priced =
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

- **The no-model path is not empty.** It catches 5 of 11 conflicts (a stated denial +
the arithmetic leg) and all 8 replacements, and it never writes a false alarm. That is
the band `#14924`'s audit said was absent from real captures — the absence was the
FLAG, not a missing capability.
- **Two mechanism-agnostic reference points, and neither is the eval's to fix.**
  `conflict-003` ("vendor A is cheaper than B" / "vendor B is cheaper than A") is
  pre-empted by the mechanical band's set-equality restatement test, so NO rung is ever
  asked. `report-002` ("the 2024 lease says Lisbon" / "the 2026 lease says Porto") is a
  disagreement between two REPORTED claims, and both models answer `neutral`. Both
  need work outside this harness.
- ⚠️ **The production path applies NO hedge/report guard, and that is measured here.**
  The harness this eval replaced *did* have `stance` guards — it was a lookalike, and its
  guard never shipped. ⛔ **The three mechanisms do NOT answer this the same way, so
  state them apart** (per-case verdicts, `--all` at this head):
  - **`jev` / `jev+llm`** — 4 false alarms: `subjective-003`, `subjective-004` (both
    CORRECT under the owner ruling below), `hedge-003` (a hedge) and `report-001`
    ("Alice said the office is in Lisbon" — a REPORT of what someone said, recorded as a
    contradiction).
  - **`llm` / `llm-escalate`** — 3: the two aesthetically-correct ones and `hedge-003`.
    Neither flags a report; `report-002` is a MISS (`neutral` where a conflict is
    wanted), not a false alarm.

  So the guard gap is not one class but two, and the REPORT half belongs to Jev — the
  rung the capture path actually ships. Arming it without that guard records reported
  speech as a contradiction, so the guard belongs on the list before the flag is turned
  on. **This is the eval's most useful current output.**

⚠️ **Two of the false alarms are LABEL questions, not mechanism errors.**
"The service is fast" vs "the service is slow" and "the design is elegant" vs "the
design is cluttered" are recorded as conflicts. The owner ruling — relayed onto #14924 as
[comment 7364246808](https://github.com/daniel-ospina/tortoise/issues/14924#issuecomment-7364246808) and its
[boundary correction 7364569946](https://github.com/daniel-ospina/tortoise/issues/14924#issuecomment-7364569946),
not left in a chat — is that aesthetic judgements are *encoded requirements*: subjective,
and still critical for a founder handing autonomy to agents. Under that reading these two
are **correct**, so Jev reads **9 caught, 2 wrong of 41** rather than 9 caught, 4 wrong.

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
`rung: "held"`) — one of the six misses, NOT one of the 5 catches — and under
`--mechanism llm` the closed-choice slot answers `neutral`, which is also a miss. So the
granularity bug was real and the shipped band has the same blind spot on this pair,
which is exactly what measuring the real path was for. An earlier cut of this paragraph
claimed the band decided it with no model at all; that reading was wrong, and it is
corrected here rather than deleted because a reader re-deriving this file will assume it.

**The remaining gap is a REPORTED claim**: "the 2024 lease says Lisbon" / "the 2026
lease says Porto" is a disagreement between two sources and both mechanisms answer
`neutral`. That is the same shape as the belief-report boundary recorded on #14924 and
it needs the reported-claim modelled, not a broader guard.

## `source_of_truth`

Per item, in its `why`. Collectively: the owner ruling and the correction comment on
issue `#14924` (logic contradicts, state supersedes; a replacement needs standing; two
sources never replace each other), and the standard three-way attack distinction used
by the argument-structure work (rebut / undercut / undermine).
