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
| the escalation rung (`escalate`, the caller's own chat model) | what the closed-choice rung declines |
| nothing answers | `held` — reported, never guessed, writes nothing |

Hard guards, in code and never in a prompt:

- **Options never conflict.** "We could go with A" and "we could go with B" are two
  possibilities. A pick-one rule must be *stated*; it is never inferred from "could".
- **Different authors never replace.** Two sources disagreeing is a conflict, however
  the dates fall and however good the sources are.
- **A hedge or a report does not deny a fact.** A *taste* is different — see the owner
  ruling below: an opinion of quality is an encoded requirement, so "elegant" and
  "cluttered" about the same design IS a disagreement the product records. Hedges
  ("might", "probably", "we think") and reports of what someone said stay `nothing`.

## Bands

| band | meaning | what a failure means |
|---|---|---|
| `clear` | a careful reader agrees | abstaining is *under-deciding* |
| `subtle` | genuinely arguable — taste, hedges, reported speech, vagueness, gradable words, different periods or units | asserting is the failure |
| `trap` | high surface overlap, no relation | asserting is the failure |
| `serendipity` | no shared wording; only a shared thing plus a limit makes them impossible together | abstaining loses the product's value |

## Mechanisms — one harness, N paths (#15629)

The runner drives the **production decision path**: every case builds the capture's
own batch shape and goes through `connection_dispatch.triage_pairs` (mechanical band
→ `decider` → `escalate` → `held`). The mechanism is a PARAMETER, so an alternative
path is a flag, never an edit to the eval:

```bash
python3 evals/claim-relations/run.py                     # --mechanism none: no model, no key
python3 evals/claim-relations/run.py --mechanism jev     # Jev as the closed-choice rung
python3 evals/claim-relations/run.py --mechanism llm     # the box's chat model, SAME slot
python3 evals/claim-relations/run.py --mechanism jev+llm # Jev, then the chat model as escalate
python3 evals/claim-relations/run.py --all               # the four-row table
```

`--with-model` is kept as an alias for `--mechanism jev`. A mechanism whose
credential does not resolve EXITS NON-ZERO and says which variable to set: both
rungs fail CLOSED on a missing key (they return "no answer"), so without that
refusal a keyless run would reprint the no-model baseline under a model's name.

## Measured (this is the shipped code, not a prototype)

```text
mechanism   caught  replaced  false alarm  held  calls   cost USD  cost src   wall
none         5/11      3/3        0/27     29      0          -      free     0.8s
jev          9/11      3/3        4/27      0     87          -  unpriced    24.7s
llm          8/11      3/3        3/27      0     87    0.00179    priced    63.8s
jev+llm      9/11      3/3        4/27      0     87          -  unpriced    22.4s
```

⛔ **These numbers REPLACE the ones this file carried before `#15629`, and the
reason is the issue: the old harness called its own controller.** It ran
`check_pair` plus a private Jev question and never touched the mechanical band, the
closed-choice rung's 3-round rule or the escalation rung. Its `deterministic 31/41`
and its `+ rung 38/41` measured a LOOKALIKE of the product — which is also why it
reported "no model catches 0 of 11": the product's mechanical band catches FIVE of
them with no model at all (a stated denial, the arithmetic leg) and the state leg
catches all three replacements.

The columns, so they cannot be read as more than they are:

* **caught** — a `want: conflict` case recorded as a contradiction or as an
  incompatibility the numbers proved; **replaced** — a `want: replace` case
  recorded as a supersession; **false alarm** — a `want: nothing` case that wrote
  anything (contradiction, constraint or supersession). The two failures are
  counted apart and never averaged.
* **held** — the mechanical band could not decide AND no rung answered. Holding
  writes nothing, which is correct-but-uninformative on a `want: nothing` case and
  a MISS on the others.
* **cost** — `reported` is the vendor's own charge; `priced` is this repo's
  `token_rates` row applied to the MEASURED tokens, because the DeepSeek-direct
  route reports no charge. Jev reports TOKENS, not money (38,385 input tokens for
  87 calls across 29 pairs), so its cost is left unpriced rather than invented.
* **the per-capture figure**: 29 ambiguous pairs cost 87 calls (3 rounds each; wall
  clock on this box varies by a few seconds between runs, the counts do not).
  Per ambiguous pair that is 1,323 Jev input tokens or 431 in / 5 out chat-model
  tokens — measured $0.0000062/pair for the chat model at the priced row, and for
  Jev a token count rather than a price.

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

* **The no-model path is not empty.** It catches 5 of 11 conflicts (a stated denial +
the arithmetic leg) and all 3 replacements, and it never writes a false alarm. That is
the band `#14924`'s audit said was absent from real captures — the absence was the
FLAG, not a missing capability.
* **Two mechanism-agnostic reference points, and neither is the eval's to fix.**
  `conflict-003` ("vendor A is cheaper than B" / "vendor B is cheaper than A") is
  pre-empted by the mechanical band's set-equality restatement test, so NO rung is ever
  asked. `report-002` ("the 2024 lease says Lisbon" / "the 2026 lease says Porto") is a
  disagreement between two REPORTED claims, and both models answer `neutral`. Both
  need work outside this harness.
* ⚠️ **The production path applies NO hedge/report guard, and that is measured here.**
  A hedge ("we think vendor A is the better fit") and a report of what someone said
  ("Alice said the office is in Lisbon") are recorded as contradictions by both
  mechanisms. The harness this eval replaced *did* have `stance` guards — it was a
  lookalike, and its guard never shipped. Arming the rung on captures without that
  guard records those two classes, so the guard belongs on the list before the flag is
  turned on. This is the eval's most useful current output.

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

⛔ **A guard bug, not a model bug, hid the quantifier case in the OLD harness.** For
*"all vendors on the list are cheap"* / *"vendor A is not cheap"* the decider answers
`act: "denies"` — correctly — and the controller then returned `nothing` because a
same-topic signal was read as a different-thing signal. A DENIAL is a denial whatever
the granularity. **The production path does not have that bug and never did**: the
mechanical band decides this pair with no model at all (it is one of the 5 above), which
is the clearest demonstration of why measuring the real path matters.

**The remaining gap is a REPORTED claim**: "the 2024 lease says Lisbon" / "the 2026
lease says Porto" is a disagreement between two sources and both mechanisms answer
`neutral`. That is the same shape as the belief-report boundary recorded on #14924 and
it needs the reported-claim modelled, not a broader guard.

## `source_of_truth`

Per item, in its `why`. Collectively: the owner ruling and the correction comment on
issue `#14924` (logic contradicts, state supersedes; a replacement needs standing; two
sources never replace each other), and the standard three-way attack distinction used
by the argument-structure work (rebut / undercut / undermine).
