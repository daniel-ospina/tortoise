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
| is the thing single-valued or a set? | a set only ever *adds*; it cannot be replaced |
| what is the second claim doing — denying / updating / adding / restating / offering a possibility / attacking relevance | only *denying* and *updating* can produce a relation |
| the same author, established from the graph | required to upgrade a conflict into a **replacement** |
| a change word ("now", "moved", "no longer", "switched") | required with the same author; arrival order is never an argument |
| a declared one-value rule | the only thing that lets two options conflict |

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

## Measured (this is the shipped code, not a prototype)

```text
deterministic legs only      31/41 = 76%   false assertion 0   false abstention 9
+ the closed-choice rung     38/41 = 93%   false assertion 2   false abstention 0
```

⛔ **The corpus GAINED a case (#14978 review round 4, finding 4) and the deterministic
figure moved with it, so both are stated rather than carried.** `conflict-041` is the
only case a declared `sumBound` can decide on its own: 40 % + 30 % of one budget is
UNDER the implicit 100 %, so the pack's tighter 50 % ceiling is what makes the pair
impossible. Before it, disabling `_declared_verdict` entirely left every declared
`sumBound` case green — the evidence artifact could not see the leg it ships.
⚠️ One serendipity case now **abstains honestly** rather than passing by accident:
*"Sam is head of sales and works full time"* / *"Sam is head of engineering and works
full time"* used to be decided because `"full time"` matched as an exact 100 % share
of a pool called `time`. That was a misparse, not a decision; the real conflict is a
cardinality question (`singleOwner`), which the deterministic legs do not answer. It
is counted among the DETERMINISTIC false abstentions — the rung decides it, so it is not
among the with-model ones — and the label was left as written.

The deterministic mode cannot reach the stated contradictions (it computes, it does
not read), which is exactly the split the model describes: arithmetic decides the
quantitative class, the rung decides the rest, and the guards keep authority over
what may be written.

⚠️ **Two of the three remaining misses are label questions, not mechanism errors.**
"The service is fast" vs "the service is slow" and "the design is elegant" vs "the
design is cluttered" are recorded as conflicts. The owner ruling — relayed onto #14924 as
[comment 7364246808](https://github.com/daniel-ospina/tortoise/issues/14924#issuecomment-7364246808) and its
[boundary correction 7364569946](https://github.com/daniel-ospina/tortoise/issues/14924#issuecomment-7364569946),
not left in a chat — is that aesthetic judgements are *encoded requirements*: subjective,
and still critical for a founder handing autonomy to agents. Under that reading these two
are **correct**, and this eval reads **40/41 ≈ 98 %**.

⛔ **The ruling's boundary, carried here so a lane applying the guard cannot over-extend
it:** it does **not** reach hedges, reports of what someone said, or vague-vs-precise
pairs — those stay `nothing` — and it does **not** license a stock-phrase list. It changes
what counts as CORRECT in this eval, and only for judgements of quality: specifically
`subjective-003` ("fast" / "slow") and `subjective-004` ("elegant" / "cluttered"). The
other two `subjective-*` cases are unchanged — `subjective-002` is a fact against a taste
and remains `nothing`. The labels have been left as written rather than quietly
edited to match the mechanism; changing them is a decision, and it is recorded here.

⛔ **A guard bug, not a model bug, was hiding the quantifier case.** For *"all vendors on
the list are cheap"* / *"vendor A is not cheap"* the decider answers `act: "denies"` —
correctly — and the controller then returned `nothing` because `shared` was
`"same_topic"` rather than `"same_single_thing"`. A DENIAL is a denial whatever the
granularity; the same-topic signal belongs to the `adds` branches, where a second ASPECT
is an addition and a second VALUE for one thing is a denial. With the guard removed,
false abstentions are **zero** and `clear` is 13/13.

**The remaining gap is a REPORTED claim**: "the 2024 lease says Lisbon" / "the 2026
lease says Porto" is a disagreement between two sources and the controller returns
nothing, because `shared == "different"` short-circuits before the `updates` branch. That
is the same shape as the belief-report boundary recorded on #14924 and it needs the
reported-claim modelled, not a broader guard.

## `source_of_truth`

Per item, in its `why`. Collectively: the owner ruling and the correction comment on
issue `#14924` (logic contradicts, state supersedes; a replacement needs standing; two
sources never replace each other), and the standard three-way attack distinction used
by the argument-structure work (rebut / undercut / undermine).
