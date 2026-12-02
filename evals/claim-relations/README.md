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
- **A hedge, a report, or a taste does not deny a fact.**

## Bands

| band | meaning | what a failure means |
|---|---|---|
| `clear` | a careful reader agrees | abstaining is *under-deciding* |
| `subtle` | genuinely arguable — taste, hedges, reported speech, vagueness, gradable words, different periods or units | asserting is the failure |
| `trap` | high surface overlap, no relation | asserting is the failure |
| `serendipity` | no shared wording; only a shared thing plus a limit makes them impossible together | abstaining loses the product's value |

## Measured (this is the shipped code, not a prototype)

```text
deterministic legs only      31/40 = 78%   false assertion 0   false abstention 8
+ the closed-choice rung     36/40 = 90%   false assertion 2   false abstention 1
```

The deterministic mode cannot reach the stated contradictions (it computes, it does
not read), which is exactly the split the model describes: arithmetic decides the
quantitative class, the rung decides the rest, and the guards keep authority over
what may be written.

⚠️ **Two of the three remaining misses are label questions, not mechanism errors.**
"The service is fast" vs "the service is slow" and "the design is elegant" vs "the
design is cluttered" are recorded as conflicts. The owner ruling on #14924 is that
aesthetic judgements are *encoded requirements* — subjective, and still critical for a
founder handing autonomy to agents. Under that reading these two are **correct**, and
the score is 38/40 = 95%. The labels have been left as written rather than quietly
edited to match the mechanism; changing them is a decision, and it is recorded here.

The remaining real gap is **quantifier scope**: "all vendors are on the list are
cheap" against "vendor A is not cheap" is decidable and the current leg abstains.

## `source_of_truth`

Per item, in its `why`. Collectively: the owner ruling and the correction comment on
issue `#14924` (logic contradicts, state supersedes; a replacement needs standing; two
sources never replace each other), and the standard three-way attack distinction used
by the argument-structure work (rebut / undercut / undermine).
