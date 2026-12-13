# `claim-relations` — conflict, replacement, or nothing

**Question:** given two statements from one business conversation, what should be
recorded between them?

**Why it is not "do they contradict".** The three answers are three different
relations, and conflating them is what produced ~50 fabricated contradictions on a
corpus that declares two (#14910/#14924). A *state change* is not a contradiction
(logic contradicts; state supersedes), and two options that could both happen are not
a contradiction at all.

## The decision model these labels encode

At this head (`#14198`) exactly four legs decide, in this order, and nothing else:

| leg | decides |
|---|---|
| **exact ordered normalized identity** (`_ordered_identity`) — Guard 1 | a restatement: the same statement, in the same order, is an entailment and costs no call |
| arithmetic over typed quantities + a declared rule — Guard 2 | a conflict, alone — 60 % + 70 % of one budget, 20 seats against 25 people |
| **the unified FOUR-way question** (`contradiction` / `replacement` / `entailment` / `neutral`) — to whichever rung answers (`jev` decider, or `escalate`) | everything the two guards above cannot settle; `replacement` maps back to `NLI_SUPERSEDE` |
| **the provenance invariant, in code** (not a prompt) | a `replacement` across two DIFFERENT sources is downgraded to `contradiction` (`#14924` owner ruling) |
| nothing answers | `held` — reported, never guessed, writes nothing |

⛔ **Three legs that used to be rows here are GONE, and reading them as present is how a
missed contradiction gets "fixed" by re-adding them:** the mechanical band's
restatement / localised-refutation test, the change-word → `replacement` rule, and the
`#15646` attribution leg (what each claim is ABOUT, decided with NO model). The `#14911`
audit measured the attribution leg alone losing **27 of 30 legitimate real-captured
contradictions**, because it answered before the model was asked. The paragraphs further
down that describe those legs are HISTORY and are bannered as such.

Hard guards, in code and never in a prompt:

- **Options never conflict.** "We could go with A" and "we could go with B" are two
  possibilities. A pick-one rule must be *stated*; it is never inferred from "could".
- **Different authors never replace.** Two sources disagreeing is a conflict, however
  the dates fall and however good the sources are.
- **A *taste* is not a hedge.** A *taste* is different — see the owner ruling below: an
  opinion of quality is an encoded requirement, so "elegant" and "cluttered" about the
  same design IS a disagreement the product records. ⛔ The other half of that guard —
  **hedges and reports of what a source said → `nothing`** — is the **MODEL's** judgement
  now, not a rule: the `#15646` attribution leg that used to decide it in code is gone
  (and it is precisely the leg that swallowed "was believed to be capped"). Rules 1-2 of
  the confirm prompt (compatible-both-true; witness versus official record) are where the
  judgement is steered; the eval's `report-0NN` cases are where it is measured.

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
through `connection_dispatch.triage_pairs` (Guard 1 exact ordered identity → Guard 2 the
arithmetic leg → `decider` → `escalate` → `held`). The mechanism is a PARAMETER, so an
alternative path is a flag, never an edit to the eval:

⛔ **THE TWO SHAPES ASK ONE PROVENANCE QUESTION SINCE `#15892` — read this block before quoting
any number below.** `--shape labelled` stamps a `source_ref` carrying the case's `author`;
`--shape production` builds the batch the CAPTURE builds — real turns (`doc_id` per document)
→ `extractor_v2._edus_from_conversation` → `extractor_v2.stamp_batch_source_identity`. They
still spell the identity differently, and a row is quoted WITH its shape. ⛔ **What that means
for the numbers in this file: the `before` / `after #15835 (PRE-#15892)` rows below were
measured BEFORE `#15892`, on a `production` shape that stamped NOTHING** (the pre-fix capture
really handed over an unlabelled batch), which is why they show `11-12/17` against `15-16/17`.
Those rows are a PRE-FIX record. ⛔ **The current head IS measured, and its numbers are in this
file**: the `after #15892 + #15835 (shipped)` rows of the block below and the note under the
table carry a live chat-model credential's `--shape production` re-measurement. ⚠️ One class is
NOT covered by it: the ordering rule (a direction stated after the deciding `LABEL:` is held)
landed after those runs, so the `held: 0` cell is unmeasured for that class — see the note under
the block, which says which cells are and are not measured. The deterministic
measurement that DOES discriminate needs no chat-model credential at all and is quoted where
it belongs below: `author: different` cases reaching Guard 5's precondition went `0/25` →
`25/25`, and `author: same` graded *SAME standing source/conversation.* `57/57` — in BOTH
shapes (`nothing-001` is the 58th `author: same` case and is NOT counted: the generators form
no pair for it, so the eval grades nothing there — see the `nothing-001` note below).

⛔ **AND THE PRECONDITION THAT MAKES THOSE NUMBERS A CONDITIONAL, NOT A GUARANTEE: the
multi-source arm needs a caller that LABELS TURNS.** A capture is a conversation, and the
default conversation contract is `{"role", "content"}` (what the capture spool writes —
`capture_spool._serialise_turn`), so a DEFAULT capture is ONE source —
`session:<id>` — and Guard 5 correctly cannot fire on it: there is no second source to
disagree. `--shape production` models the caller that states a turn's identity (`doc_id` >
`source_id` > `source_ref`), because that is the only shape on which the cross-source
question is decidable at all. Measured with plain turns instead (`/tmp` probe over all 83
cases): the same 25 `author: different` cases reach Guard 5's precondition **`0/25`** and are
told *SAME standing source/conversation.* — which is CORRECT for a single-source capture, and
is why the eval's one-author cases are it. Wiring turn identity through the capture spool and
the document ingest is follow-up work, not something this file assumes.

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
python3 evals/claim-relations/run.py --mechanism llm-escalate --shape production  # chat model, escalate slot (1 triage + 1 confirm/write) — THE SHIPPED MEASUREMENT
python3 evals/claim-relations/run.py --mechanism jev+llm --shape production   # Jev, then the chat model as escalate
python3 evals/claim-relations/run.py --all                 # the five-row table
```

`--with-model` is kept as an alias for `--mechanism jev`. A mechanism whose
credential does not resolve EXITS NON-ZERO and says which variable to set: both
rungs fail CLOSED on a missing key (they return "no answer"), so without that
refusal a keyless run would reprint the no-model baseline under a model's name.

⛔ **`llm` and `llm-escalate` are different sights of the same model, and the
difference is the one an operator arming the capture needs.** `llm` puts it in the
DECIDER slot, where the ladder asks 3 times and requires 2-of-3 agreement;
`llm-escalate` puts it in the ESCALATE slot, which asks ONCE per PAIR on the triage — the
shape `TORTOISE_S3_DISPATCH_ESCALATE=1` alone actually arms on a capture. Measuring only
the first would describe a mechanism nobody can arm. ⛔ "Asks once" is the TRIAGE call:
a proposed `contradiction`/`replacement` then pays ONE MORE call, the reasoned confirm
(`#14198`), which is why the armed row's call count is 116-120 for 83 cases (it was
~124 before the cross-source provenance fix; quote the row, not this sentence).

⛔ **WHICH ROW TO QUOTE, because the two flags give two profiles.**
`TORTOISE_S3_DISPATCH_ESCALATE=1` alone → the `llm-escalate` row (the shipped default).
**Both** flags (`TORTOISE_S3_DISPATCH_JEV=1` + `TORTOISE_S3_DISPATCH_ESCALATE=1`) → the
`jev+llm` row: since `#15834`, Jev (`dispatch_decider` → `nli_choose`, 1-shot with NLI
relation criteria) runs Stage 1 and resolves non-mutating pairs (`neutral` / `entailment`)
directly, while every mutating proposal (`contradiction` / `replacement`) routes through
the escalate model's Stage-2 reasoned confirm-on-write (`#14198` + `#15835` `NEWER:` gate).
`TORTOISE_S3_DISPATCH_JEV=1` ALONE (`--mechanism jev`, with `TORTOISE_S3_DISPATCH_ESCALATE=0`)
now fails CLOSED on proposed writes: non-mutating pairs resolve on Jev, and every mutating
proposal is held rather than written unconfirmed (`#15834`). ⚠️ Before `#15646` those two
profiles had DIFFERENT false alarms (`report-001` only on the decider rung), which is
why the report half of the guard was once attributed to Jev rather than to the escalate
rung. ⚠️ That distinction is MOOT for the corpus `#15646` measured — every armed row
THERE recorded the same two false alarms, both aesthetic. ⛔ It is NOT moot at this
head: under `#14198`'s seam the `llm-escalate` row records report-class alarms and the
SET moves between runs — the by-class table below carries what was observed at this head,
and the run's own `false_alarm` list is the artifact to diff. Read the row for the
configuration you are arming; do not inherit the pre-`#14198` reading of it.

⚠️ **A credential that is PRESENT but cannot succeed is refused too, not scored.**
The variable check is necessary and not sufficient: an expired or scope-limited key, a
provider outage, or a key that cannot serve the resolved model family all pass it and
then fail CLOSED into "no answer", which reads exactly like a model that declined.
Attempts are counted separately from successes and a rung that was asked and never
answered raises `MechanismUnavailable` (non-zero, with the transport error) instead of
printing the no-model baseline under the model's name.

## Measured (the shipped MECHANISM; the `llm-escalate` row below is a PRE-`#15835` ROW)

```text
mechanism     caught  replaced  false alarm  held  calls   cost USD  cost src   wall
none           4/17      0/11       0/55      78      0          -      free  0.4-4 s
llm-escalate  15-16/17   11/11      3-5/55      0   116-120  0.0083-0.0087  priced  85-116 s
```

⛔ **THE `llm-escalate` ROW ABOVE IS A PRE-`#15835` HEAD** — it restates the `before` column of
the before/after block below for the CONFLICT and `replaced` cells and aggregates the pre-gate
runs (`4-5` / `3` / `5`) for the rest, which is why its false-alarm range is `3-5/55` where that
column reads `3-4/55`: the column is a 3-repeat subset of the range. Its CALLS / COST / WALL
cells are pre-gate too — `CONFIRM_MAX_TOKENS` went `110 → 120`, and the post-gate runs below are
priced ABOVE the row's range. On the
combined post-`#15892`+`#15835` head (3 repeats per shape, `deepseek-v4-flash`, `116-119` calls,
`$0.00915-$0.00946` priced, `85-93 s`), `--shape production` measures **`17/17` conflicts,
`11/11` replaced, `3/55` false alarms, `0` held** (3/3 runs) and `--shape labelled` measures
**`16-17/17` conflicts, `11/11` replaced, `3/55` false alarms, `0` held** (3/3 runs). ⛔ **Do
not read `15-16/17` as the shipped conflict cell of a head after `#15892` + `#15835`** — the
block below separates each head on purpose. The `3-5/55` FALSE-ALARM range is unchanged by the
gate (all six post-`#15892`+`#15835` runs sat at its floor, `3`).

⛔ **THOSE NUMBERS PREDATE THE ORDERING RULE.** The live eval was run at a head that carried the
`NEWER:` slot but not yet the rule that a direction stated AFTER the deciding `LABEL:` line is
held (`_parse_confirm`: `newer_matches[-1].start() > label_matches[-1].start()` → `(None, True)`).
The measured parser ACCEPTED such a reply, so `held: 0` measures the class the prompt asks for and
not that one; no run reported a post-label reply, and the rule can only turn an accepted
confirmation into a hold, never the reverse — but the cell is unmeasured for it until the eval is
re-run at a head that carries the rule. ⛔ Do not relax the rule to fit the old number (`#15835`
plan: "NEVER relax fail-closed parsing").

⛔ **ALL THREE CELLS ARE EVERY RUN'S RANGE, AND THIS TABLE MUST AGREE WITH THE PROSE BELOW
IT.** The paragraph under this table enumerates the runs the range is built from (`4-5`
authoring, `3` later, `5` at `b0145ec`), so the aggregate min is **3** and the max is **5**;
an earlier cut of this table stated `4-5/55`, `117-119`, `$0.0084-0.0085`, `85-86 s` — the
AUTHORING runs only — which silently dropped the widest run from the very row a reader is
told to quote. The same understatement reached the approval delta below: at `3/55` it is
**1-2 worse** than the approval's `1-2/55`, not `2-4`. ⛔ Diff the run's own `false_alarm`
LIST, which names which rows fired; the count alone cannot tell you which. ⛔ **NO LINE
NUMBERS ARE CITED HERE ON PURPOSE** — this block is edited often, and a `Line NN` reference
is wrong on arrival, which is the one class of claim `AGENTS.md` forbids outright.

⛔ **RE-MEASURED AT `#14198`'s HYBRID SEAM, AND THE OLD ROWS ARE SUPERSEDED.** The
`scope` band, the `#15646` attribution leg and the `#15645` continuity reader are GONE:
the verdict is the exact-ordered-identity guard, the arithmetic leg, then ONE four-way
question to the model with a reasoned confirm-on-write pass. So `none` is no longer a
recall mechanism at all — it catches the 4 pairs ARITHMETIC proves and holds everything
else, which is the fail-closed direction the product wants from a box with no credential
(`llm_choice.is_available()` false). The armed row is the shipped configuration.

Measured on this box with `deepseek-flash` (the provider accepted `deepseek-v4-flash`
and served `deepseek-flash`), **runs of the provenance wording the shipped seam carried BEFORE
`#15835`'s direction slot, on the `labelled` shape**: **15-16/17 caught, 11/11 replaced,
3-5/55 false alarms, 0 held, 116-120 calls, `$0.0083-0.0087` priced, 85-116 s**. ⛔ **EACH CELL
IS EVERY RUN'S RANGE.** `11/11` has agreed in every run of every head, so THAT cell is a point
and must not move; ⛔ **at a PRE-GATE head `caught` is NOT** — a cycle-2 re-run measured `15/17`
twice out of four (`report-002` → `neutral`), so the PRE-GATE conflict cell is a RANGE and an
earlier cut of this paragraph wrongly called it a point. ⛔ **AT A HEAD AFTER `#15835` IT IS A
NARROWER RANGE, NOT A POINT**: `17/17` on the PRE-`#15892` post-`#15835` head (3/3 runs at
`ccbf155f1e8`) and **`16-17/17`** across the 3 runs taken on the combined
post-`#15892`+`#15835` head — the `16` is `serendipity-002` going `neutral` — with
`production` at `17/17` over those same 3 runs. ⛔ **So it is still a range, and calling it a
point here was the same mistake this paragraph names two sentences above**; what the gate did
was move the range's FLOOR from `15` to `16`. **The before/after block below is what a
post-gate re-run is compared against — not the row above**, which is the pre-gate baseline that
block's `before` column restates. An earlier cut also said "four consecutive runs" and quoted an
aggregate `74-76/83 = 89-92 %` that no single run produced. ⛔ **THE CONFLICT, FALSE-ALARM AND
COST CELLS ALL MOVE RUN TO RUN** across pre-gate heads (the authoring lane measured 4-5 and
`$0.0084-0.0085`; a later re-run 3, this PR's own run at `b0145ec` **5** at `$0.00861` over 120
calls and 115.8 s), so a PRE-GATE re-run outside them is expected sampling, not a regression —
what must NOT move is `replaced`, and the case to diff is the `false_alarm` list, which names
which rows fired.

⛔ **HOW THE TWO SHAPES COMPARE — BEFORE AND AFTER `#15892` + `#15835`.**
MEASURED, not argued (`--shape labelled` vs `--shape production`, one command, same box, same
session, `llm-escalate`, 3 repeats per cell): first as a before/after pair across `#15835` on
the pre-`#15892` head (where capture carried no source identity), and then on the combined
post-`#15892`+`#15835` head (`deepseek-v4-flash`, `116-119` calls, `$0.00915-$0.00946` priced):

```text
shape        head                             caught    replaced  false alarm  fired
labelled     before #15835                    15-16/17  11/11     3-4/55       subjective-003, subjective-004,
                                                                               report-015, [report-021 in 2/3]
             after #15835 (PRE-#15892)        17/17     11/11     3/55         subjective-003, subjective-004,
                                                                               report-015
             after #15892 + #15835 (shipped)  16-17/17  11/11     3/55         subjective-003, subjective-004,
                                                                               report-015
production   before #15835 (PRE-#15892)    11-12/17     11/11     6/55         subjective-003, subjective-004,
                                                                               report-005, report-015, report-021,
                                                                               polarity-001
             after #15835 (PRE-#15892)        13-15/17  11/11     4-6/55       subjective-003, subjective-004,
                                                                               report-005, report-015, and
                                                                               intermittently report-014 / polarity-001
             after #15892 + #15835 (shipped)  17/17     11/11     3/55         subjective-003, subjective-004,
                                                                               report-015
```

### Jev Stage-1 + Stage-2 Confirmation Matrix (`#15834`, `--shape production`, 83 cases)

Measured live on this box (`jev-latest` → `jev-1.14.0`; apples-to-apples Stage-2 confirm arms
on `gemini-3.1-flash-lite` with `0` transport errors):

```text
configuration                                     score       caught   replaced  false alarm  held  jev calls  llm calls   wall
PRE-FIX jev (classify_decider 2-of-3, unconf.)     40/83 48%   17/17     0/11      32/55 58%     0       234          0    57.2 s
post-fix --mechanism jev alone (fail-closed)      59/83 71%   4/17      0/11      0/55 0%       48        78          0    18.9 s
jev NLI-prompted 2-of-3 (unconfirmed ablation)    59/83 71%   17/17    11/11      24/55 44%     0       234          0    54.3 s
jev NLI-prompted 1-shot (unconfirmed ablation)    60/83 72%   17/17    11/11      23/55 42%     0        78          0    19.4 s
jev NLI-prompted batched (bs=5..40, unconf.)      67-72/83    16-17/17 11/11      11-16/55      0      2-16          0   0.8-3.8 s
Arm 1: PRE-FIX jev 2-of-3 + Stage-2 (ablation)    67/83 81%   17/17    11/11      16/55 29%     1       234         54   197.4 s
Arm 2: jev NLI 1-shot + Stage-2 confirm (#15834)  68/83 82%   17/17    11/11      15/55 27%     0        78         47   130.7 s
Arm 3: pure llm-escalate (same confirm model)     68/83 82%   16/17    11/11      14/55 25%     0         0        119   404.4 s
```

⛔ **`PRE-FIX` and `ablation` rows are NOT reproducible from this tree.** `--mechanism jev` now
runs `s2_decision_seam.dispatch_decider` (1-shot NLI relation prompt), so the `classify_decider`
2-of-3 rows record what the flag did BEFORE this change, and the ablation rows were produced by
editing the wiring mid-investigation. The `post-fix` row IS the `--mechanism jev` wiring at this
head, measured with `TORTOISE_S3_DISPATCH_JEV=1` and **no** Stage-2 confirm model wired
(`TORTOISE_S3_DISPATCH_ESCALATE=0`): every proposed `contradiction`/`replacement` is HELD rather
than written unconfirmed, which is why `replaced` is `0/11` and `held` is `48` (`jev-1.14.0`,
this PR's verification run). ⛔ This is NOT the shipped default — `TORTOISE_S3_DISPATCH_ESCALATE=1`
alone (the `llm-escalate` row) is, and it CONFIRMS every mutating write rather than holding it.

⛔ **What this matrix settles (`#15834`):**

1. **2-of-3 self-consistency on Jev is NOT a substitute for Stage-2 confirmation** — shipped
   `jev` scored `40/83` (`0/11` replaced, `32/55` false alarms), worse than `--mechanism none`
   (`59/83`); even with proper NLI criteria, 2-of-3 (`24/55` FA, `234` calls) was strictly worse
   than 1-shot (`23/55` FA, `78` calls) at `3×` the spend and latency.
2. **Shipped `classify_decider` asked the wrong question** (`_CLASSIFY_QUESTION` with bare
   `{k: k}` criteria), causing `0/11` replacements and forcing `25` Stage-2 overrides in Arm 1.
   Switching the dispatch decider to `s2_decision_seam.dispatch_decider` (`nli_choose`, 1-shot)
   matches pure `llm-escalate` on the same confirm model (`68/83` vs `68/83`, `28/28` vs `27/28`
   recall) while cutting chat-model calls by `60 %` (`47` vs `119`) and enforcing `#14198` +
   `#15835` on every mutating write (and failing closed to `held` when no confirm model is wired).

⛔ **`report-021` is absent from all post-`#15835` runs (0/6 on the pre-`#15892` pair and 0/6
on the combined post-`#15892`+`#15835` head) and was present in five of six baseline runs**
(2/3 `labelled`, 3/3 `production`). `replaced` held `11/11` and `held` `0` in every run of
every head — the direction gate does not trade a miss for a write. On the pre-`#15892`
`production` head, `report-014` (*"the office is said to be in Lisbon"* / *"the office is in
Porto"*) fired in 2/3 runs and `report-005` in 3/3 runs; once `#15892` (`#15999`) threaded
capture source identity onto `--shape production`, both `report-005` and `report-014` dropped
to **0/3** (`0/6` across both shapes), converging `production` (`17/17`, `11/11`, `3/55`, `0`
held in 3/3 runs) with `labelled` (`16-17/17`, `11/11`, `3/55`, `0` held in 3/3 runs).

**Why they differed.** `batch_for` stamps each point with a `source_ref` carrying the case's
`author` field, so the labelled shape asks the model with "SAME standing source/conversation."
(58 `author: same` cases) or `_CROSS_SOURCE_PROVENANCE` (25 `author: different` cases). The ONE
production caller — `extractor_v2`'s `dispatch_connections(complete_list)` — then handed over
the OUTPUT_CONTRACT shape, whose points carried **no** `doc_id` / `source_id` / `source_ref`,
because the `source_ref: "session.md"` stamps live on the WRITE payload entries those points
become — built later and separately — and never reached that batch. So every production pair
took `_provenance_line`'s THIRD arm — *"No source identity distinguishes the two sides (treat
them as one conversation; …)"* — a sentence this eval's labelled shape never emits.

**Two consequences it had, both load-bearing, and both now closed by `#15892`:**

1. **Recall on the capture path was `11-12/17` before `#15892` (`13-15/17` with `#15835`
   alone), not `16-17/17`** — `report-002`, `report-007`, `report-009`, `report-010`,
   `report-020` were decided `neutral` under the unlabelled provenance sentence. On the
   combined post-`#15892`+`#15835` head, `--shape production` now measures **`17/17`** in 3/3
   runs, converging with `--shape labelled` (`16-17/17`, 1 run missing `serendipity-002`).
2. **Guard 5 did not fire on the capture path.** The provenance invariant needs
   `_same_source(...) is False`; the both-unstated arm cannot return it. The invariant held for
   any caller that SUPPLIED a source — which is why the eval could exercise it — and on the
   capture path it was a PROMPT sentence, not a code gate. `extract_session_v2` now stamps the
   identity before the batch reaches the dispatch, so the gate is reachable there: measured
   deterministically (no model, all 83 cases) `0/25` → `25/25` on the `author: different`
   cases, `57/57` *SAME standing source/conversation.* on the PAIR-FORMING `author: same`
   ones (`nothing-001` forms no pair), in BOTH shapes.

**`report-005` therefore also reappeared on the pre-`#15892` production shape**, which is why
the paragraph below was corrected: its absence was measured under the labelled sentence. On the
combined post-`#15892`+`#15835` head, `report-005` is absent in **3/3** `production` runs and
**3/3** `labelled` runs.

✅ **The fix landed as `#15999`** — an episode/document identity is threaded onto the capture
batch's items at extraction time (`extractor_v2.stamp_batch_source_identity`, from the turn
each point resolved to), so `_same_source` grades real sides on the shipped path rather
than taking its both-unstated assumption. `_same_source`'s own docstring used to name that
threading as deferred ("it is not done here"); it now points at the stamper.

The honest reading of this table is now converged: *both `production` (`17/17`, `11/11`, `3/55`,
`0` held) and `labelled` (`16-17/17`, `11/11`, `3/55`, `0` held) grade the same provenance
question with source identity live.*

⛔ **THE ROW ABOVE REPLACES `13-15/17` AND `4-6/55`, AND THE REASON IS A FIX, NOT A
RE-CUT.** Those figures were measured with the cross-source provenance hint that ended
*"if incompatible, choose contradiction"* — which ordered a contradiction for EVERY
`author: different` pair, including the report-vs-world class the `#14924` ruling's own
boundary excludes. `_CROSS_SOURCE_PROVENANCE` now names the ruling's two classes (two
impersonal standing records → `contradiction`; a person's report or a record against an
unattributed world fact → `neutral`), and under the LABELLED shape `report-005` — the
measured false assertion that sentence produced — leaves the `false_alarm` list, while
conflict recall moves from `13-15/17` into `15-16/17`. ⛔ **On the PRE-`#15892` `production`
shape it came back** (see above): the fix is real, and its reach was the labelled shape until
`#15999` threaded the identity onto the capture's own batch.

⛔ **ON THE COMBINED POST-`#15892`+`#15835` HEAD, `production` EXCEEDS THE OWNER-APPROVED
CONFLICT BAND, `labelled` SITS AT OR ABOVE ITS UPPER EDGE, BOTH REPRODUCE THE APPROVED
REPLACEMENT NUMBER, AND BOTH HOLD A 1-CASE FALSE-ALARM DELTA — STATED
HERE, NOT ABSORBED.** The approval (`#14198` comment `7597462470`) records the validated
mechanism as `15-16/17` conflicts, `10/10` replacements and `2-3/56` false alarms (`1-2/55`
excluding `report-028`) over 238 pairs and 3 independent repeats. On the combined head (3
repeats per shape): `--shape production` measures **`17/17` conflicts (3/3)**, **`11/11`
replacements**, **`3/55` false alarms** (`subjective-003/004` and `report-015`), and **`0`
held**; `--shape labelled` measures **`16-17/17` conflicts**, **`11/11` replacements**,
**`3/55` false alarms** (the same three cases in every run), and **`0` held**. At `3/55`, false
alarms sit **1 above** the `1-2/55` approved upper bound (with `subjective-003/004` kept as
disagreements under `#14924`, leaving `report-015` as the single persistent false alarm) — and
`report-021`, `report-005`, `report-014`, and `polarity-001` are all `0/6`. ⛔ **The
false-alarm residual is NOT one cause, and this paragraph does not pretend otherwise** — a
provider snapshot, a re-cut prompt, or the approval's with/without protocol would each move
it — so it is NAMED rather than explained away. `#15835` is no longer among it: the reversed-
order update is closed FOR A DECLARED REVERSAL — the CODE gate enforces label-vs-declaration
consistency — and `report-021` is absent from every post-change run recorded here (0/6
pre-`#15892`, 0/6 on the combined head). ⛔ **Read that
narrowly, because the gate's scope is exactly this:**
`_parse_confirm` enforces *label↔declared-direction consistency* — a direction the model
STATES as reversed is demoted to `neutral` or held. It never reads the statements, so whether
the model states the RIGHT direction is still prompt credit, and THAT is what the eval
measures (absent 12/12 across both post-`#15835` measurement rounds). A lane that reads "closed
by a CODE gate" as "the class cannot recur" would retire the measurement and lose the early
warning. `#15834` (the jev rung's missing
Stage-2 confirm) is now closed by routing mutating Jev proposals through Stage-2 confirm
(or holding them fail-closed when no confirm model is wired); none of the `llm-escalate`
alarms above comes from that rung.

The false alarms, BY CLASS — the UNION over the runs on this box, because naming them
"report-vs-world and its neighbours" hid the one that matters. ⛔ **The SET moves between
runs as well as the count, and that is why the before/after table above lists both heads**
(the `false_alarm` list is printed per run, and it is the artifact to diff — not this table):

| case | shape | what it is |
|---|---|---|
| `subjective-003/004` | *"the service is fast" / "slow"* | aesthetic; the `#14924` ruling says these ARE correctly recorded as disagreements |
| **`report-005` — CLOSED** | record vs world — **0/3 `labelled` and 0/3 `production` after `#15892`** (was 3/3 on pre-`#15892` `production`) | *"the 2026 lease says the office is in Porto"* against *"the office is in Lisbon"* — a report contradicting an unattributed world claim, which the `#14924` ruling's boundary keeps `nothing`. Fired on `production` only while the capture batch carried no source identity; once `#15999` threaded source identity so `_CROSS_SOURCE_PROVENANCE` fires on capture, `report-005` dropped to 0/3 on both shapes |
| `report-015` | **multi-valued target** (rule 1) | *"the lease says the landlord pays Alice"* / *"…pays Bob"* — `author: same`, ONE record: a landlord can pay two people, so a swapped name is not one slot with two values (it is NOT a witness-vs-record pair, which rule 2 keeps as `contradiction`) |
| `report-014` *(pre-`#15892` production only; 0/6 after `#15892` + `#15835`)* | **passive report vs world** — 2/3 on pre-`#15892` `production`, **0/3 `production` and 0/3 `labelled`** after `#15892` + `#15835` | *"the office is said to be in Lisbon"* / *"the office is in Porto"* — the same report-vs-world class as `report-005`; disappears once `_CROSS_SOURCE_PROVENANCE` reaches the capture batch |
| `polarity-001` *(intermittent)* | **past-belief cue over a COMPATIBLE pair** | *"the nightly job performs hot-region compaction"* / *"the nightly job was believed to be routine maintenance"* — two DIFFERENT predicates, both true; the confirm prompt's `was believed to be X` keep-rule is meant for a belief the current reality RULES OUT, and here nothing is ruled out |
| **`report-021` — CLOSED** | **reversed-order update** — was a false alarm, now recorded `neutral` | *"the lease NOW says 1200"* / *"the lease says 1000"* — the update cue is on **A**, so the positional label ("B updates A") marked the FRESH value superseded. Stage 2 now states the direction (`NEWER: A\|B\|NONE`) and `_parse_confirm` enforces it in code: `NEWER: A` becomes `neutral`, an absent or ambiguous direction holds the pair |

⛔ `report-014` (pre-`#15892` `production` only; `neutral` in 3/3 runs on the combined
post-`#15892`+`#15835` head) and
`polarity-001` are the two residuals to watch, and both are named rather than tidied — each
fires intermittently. ⛔ **`polarity-001` is not the direction gate's doing; `report-014` IS** —
it appears only after the direction line, and only on the pre-`#15892` `production` shape
(`0/3` before, `2/3` after), clearing again on the combined head (`0/3` on both shapes).

- `report-021` — ⛔ **NOT a residual any more (#15835).** The mechanism could express direction
  only as *"B replaces A"* and nothing downstream could see a REVERSED answer (both points
  share one session window); the confirm leg now asks for the direction as its own bare token
  and the CODE gate enforces it, so a DECLARED reversal is demoted to `neutral` or held, and an
  absent or ambiguous declaration holds the pair. ⛔ **What the gate does not do:** it never
  reads the two statements, so a model that declares `NEWER: B` on a reversed pair still mints
  the reversed write — that residual is the prompt's `NEWER:` reading, and it is what the
  eval's 6-of-6 absence measures rather than proves. The row stays in this table as the
  measured closure and the early warning, not as a guarantee.
- `polarity-001`: the `was believed to be X` cue is a KEEP rule in the confirm prompt
  (`llm_choice._SYSTEM_NLI_CONFIRM_REASONED` rule 5) written for *"an outdated assumption
  ruled out by concrete current reality"*. Both sides here are true under different
  predicates, so nothing is ruled out and the write is a false alarm. It is the same
  belief-cue surface `#14198` opened up on purpose — the mechanism now SEES reported belief
  where the retired parser saw `neutral` before asking — so its over-write direction is the
  cost of the recall this PR bought, measured on the arm that matters.
- `report-014`: a passive report ("is said to be") against a bare world claim. Rule 2 of the
  confirm prompt already puts this class in `neutral`, and it did so at the baseline head on
  the `labelled` shape; the new direction line cost it on the shape where rule 2's provenance
  sentence is never emitted. Recorded here as a prompt-wording residual, with no issue of its
  own because it is not yet shown to be stable (2 of 3 runs, one class).

Neither is settled by this corpus; both are the kind of residual the eval exists to keep
visible instead of burying.

⛔ The corpus arithmetic moved with `report-028` (its `want` is now `replace`: one
source explicitly UPDATING its own claim over time is a supersession, and the old
`nothing` label encoded the retired `#15652` regex negation bar rather than product
semantics), so the columns are 17 conflicts + 11 replacements + 55 `nothing` = 83.

⛔ **Stage 2 was measured ON and OFF, and ON won.** Withholding the proposed label from
the confirmation message ("confirm or correct it" → just "answer") measured 6 and 8
false alarms against 5 and 5 with it, on the same pack and model: the second call's task
is to confirm a specific write, and a model handed only the pair re-derives the first
answer from the same one-sided evidence. The `LABEL:` line is still parsed from scratch
against the offered set, so the proposal cannot become the answer by default.

⚠️ **HISTORICAL, kept because they are the record of how this seam got here** — the rows
below were measured on the RETIRED matcher and are not reproducible from this tree
(neither its `none` nor its armed behaviour exists any more). The mechanism NAMES `jev`,
`llm` and `jev+llm` still run and now pose the four-way question, but no row below
measures that: they are the old matcher's output under those three names.
`jev           16/17     10/10       2/56       7     72          -  unpriced   17-32 s`
`llm           15-16/17  10/10       2/56       7     72    0.00148    priced   48-53 s`
`jev+llm       16/17     10/10       2/56       7     72          -  unpriced   18-31 s`

⛔ **`llm-escalate` IS THE SHIPPED DEFAULT** (`#15629`, owner decision on
`#14924` option B), and the paragraph below is the RETIRED matcher's measurement of it —
read the table above for the current seam: `TORTOISE_S3_DISPATCH_ESCALATE` resolves ON when unset and the
explicit `=0` is the escape hatch. ⛔ **The row to quote for a capture is the
`llm-escalate` row in the CURRENT table (`15-16/17`, `11/11`, `3-5/55`, `116-120` calls,
`$0.0083-0.0087`) — and it is a `labelled`-shape row, so read it with the shape block above
before you use it for shipped recall. ⛔ **EXCEPT ITS CONFLICT CELL, WHICH IS PRE-`#15835`** —
take that one from the before/after block above (`16-17/17` after the `NEWER:` gate), and note
its CALLS / COST / WALL cells are pre-gate too (`CONFIRM_MAX_TOKENS` grew `110 → 120`) — the
post-gate runs sit at the row's own CALL range (`116-119`) and are PRICED above it, as the note
under the table states. ⛔ **The PRE-`#15892` capture handed over an unlabelled
batch, which measured `11-12/17`; `#15999` threads the identity at extraction time, and the
`production` shape re-measured on the combined head WITH a credential reads `17/17 / 11/11 / 3 / 0`
— 3/3 runs, so `#15999` reaching the write path is measured rather than assumed** — NOT the
24-call figure in this historical paragraph — an earlier cut of
this sentence pointed at the retired row and so understated the shipped default's cost
~18x. `jev+llm` is what both flags arm, and `llm` is a slot no production flag wires. The
re-measured row at the head this became the default: **15–16/17 caught, 10/10
replaced, 2 false alarms (both `subjective-003/004`, the aesthetic pairs the `#14924`
ruling says ARE correctly recorded), 24 calls, `$0.00049`, ~19 s** — the two catch
figures are two runs of the same command (`15/17` at this head, `16/17` on the
authoring lane), not a range invented to cover a miss: the retired slot asked ONCE per
pair with no confirm pass, so a non-answer fell closed to `held`, which is the wobble
the paragraph under the table already explains. Its false-alarm count did NOT move
between those runs. ⛔ Do NOT read a confirm call into those 24 calls: this paragraph
describes an artifact that had none, which is why its cost is ~18x below the current
row's.

⛔ **THE CORPUS GREW TWICE, AND THE COLUMNS ARE NOT COMPARABLE ACROSS THOSE STEPS** —
41 cases at `#15645`'s parent, **54** after `#15645` (the thirteen `continuity-0NN`
classes: the seven measured classes of the `#15630` guard plus a control), **83** after
`#15646` (the 29 `report-*`/`hedge-*` cases). Read the pair, not the rate.

| corpus | `none` caught | `none` replaced | `none` false alarms | `none` held |
|---|---|---|---|---|
| 41 cases (parent) | 5/11 | 3/3 | 0/27 | 29 |
| 54 cases (`#15645`) | 5/11 | 8/8 | 0/35 | 37 |
| 83 cases (`#15646` head, RETIRED matcher) | **12/17** | **10/10** | **0/56** | **31** |
| 83 cases (`#14198` hybrid seam) | **4/17** | **0/11** | **0/55** | **78** |

⛔ **THE PARAGRAPHS BELOW DESCRIBE THE RETIRED MATCHER** (`#15646` head). They are kept
as the record of what that mechanism measured; none of it is reproducible from this tree,
because neither the band nor the legs exist any more. The `#14198` row above is the
current reading of the same corpus.
⚠️ **ONE EXCEPTION, and it is marked: a paragraph below that carries a "⛔ AT THIS HEAD"
sentence is CURRENT there and history elsewhere.** Those sentences repair, in place, the
claims that would otherwise send a reader to re-add a leg this change deleted (the
`conflict-003` bullet and the no-model-path bullet are the two CLAIM-AREAS, in three
paragraphs). Reading the banner as
covering them whole is how a deleted guard gets re-implemented.

The 83-case row is RE-MEASURED here, and it is the two legs adding, not trading: the
attribution leg answers six of the seventeen conflict pairs the band could not
(`report-002/003/007/009/010/020`), the continuity guard keeps its replacements, and
neither leg asks a rung. With the attribution leg forced `False` on the same 83-case
corpus the `none` row reads `6/17`, `10/10`, `0/56`, `63 held` — so the leg is worth
+6 caught and −32 held at no cost, and it loses nothing the band had.

⛔ **THE ARMED ROWS ARE RE-RUNS ON THE MERGED 83-CASE CORPUS — and the LIMIT of their
provenance is stated, because the difference between a re-measured row and a CARRIED one is
the whole rule.**
An earlier cut carried them with a `‡` ("no credential resolves on this box"). They were then
re-run where the Jev and chat-model keys DO resolve — on the authoring lane's box, at the head
this table ships from — and the figures above are those runs': more than one run per row, which
is why several cells are RANGES (the `llm-escalate` row below says so outright). ⚠️ **There is NO committed run
artifact and the record names no host**, so this paragraph is not evidence a reader can check
from here: what makes the difference mechanical is re-running the one command
(`uv run python evals/claim-relations/run.py --all`) on a box whose keys resolve, and a box
where they do not — one whose `s2_decision_seam.is_available()` and
`llm_choice.is_available()` both return `False` — can neither confirm nor
contradict an armed figure. Quote an armed row with that caveat attached, and never quote a
carried one as a run. `calls` fell with the corpus arithmetic (90 → **72** on the 3-round
decider, 30 → **24** on the single-shot escalate) because a pair the attribution leg decides
is never offered to a rung.

⚠️ **The `llm-escalate` row wobbles WIDER than ±1 case, and the reason is the shape of
that slot rather than noise in the verdict.** It asks the model ONCE per pair with no
2-of-3 vote, so when the provider answers nothing for some pairs they fall CLOSED to
`held` — `MechanismUnavailable` refuses the run only when NOTHING answered — and both
`held` and `calls` move together. Measured on the same command at this head: one run
asked **24** pairs (7 held, 15 caught) and another asked **12** (19 held, 14 caught), with
`0.0004945` vs `0.000246` priced. The three-round decider rows did not move their `calls`
in any run (72 every time), which is the same asymmetry, one slot over: a vote absorbs a
missing answer, a single shot does not.

⛔ **THE QUESTION THE TABLE ABOVE CANNOT ANSWER.** Each of those rows grades ONE tree,
which is not the same question as *"is the merged tree better than either side alone"* —
and that question has to be measured on ONE corpus, because the two lanes brought
different case sets with them:

| dispatcher, all 83 cases, no model | caught | replaced | false alarms | correct |
|---|---|---|---|---|
| `origin/main` before `#15646` (`#15645` only) | 6/17 | **10/10** | **0/56** | 72/83 (86.7%) |
| the attribution leg alone (no continuity guard) | **12/17** | 6/10 | **4/56** | 70/83 (84.3%) |
| **MERGED (this tree)** | **12/17** | **10/10** | **0/56** | **78/83 (94.0%)** |

⛔ **How the outer two rows were measured, so they are reproducible rather than asserted.**
There is no flag that disables either guard, so each side's `connection_dispatch.py` was
loaded as a module and driven through THIS file's harness (`verdict_for(case, "none")`) on the
one merged 83-case set — a tree from BEFORE `#15646` merged (`#15645`'s own head) for the
first row, a tree that has the attribution leg and NO `continuity_is_evidence` arm (that
branch's own HEAD from before main — by then carrying `#15645` — was merged into it, i.e. the
merge's FIRST PARENT) for the second, this tree for the third. ⛔ Each outer row is named
by the PROPERTY that makes its figures appear, not by a sha or a branch TIP, because the names
that used to identify those two trees (`origin/main`, and the branch tip) have both moved.
⚠️ `origin/main` ITSELF no longer reproduces the first row: main now carries both legs, so
driving main's file through the same harness yields the MERGED row, not the 6/17 one — the
tree that reads `6/17` is `#15645`'s, which is what the row's label says. ⚠️ The same has
happened to the second row's branch: its tip now carries both legs because main — which by
then carried `#15645` — was MERGED into it, so it also yields the MERGED row (measured).
⛔ The second row reproduces from that branch's HEAD BEFORE the merge — the merge's first
parent — and the absence of a `continuity_is_evidence` arm is necessary but NOT sufficient to
pick a tree: every commit of the branch lacks the arm (measured: 0 references across the whole
range), yet only some reproduce `4/56` — others give `7/56`, `6/56` or `10/56` on the same
83-case set (measured), because the dispatch module is not byte-identical across that range.
So read the figures as that pre-merge head's, identified by its position, not by the arm's
absence and not by the branch name.

Same cases, same scopes, same scoring; only the dispatch module differs. The MERGED row
reproduced `run.py --mechanism none` on the `#15646` tree exactly (12/17, 10/10, 0/56, 31
held, 78 correct). ⛔ At this head the same command prints the `#14198` row instead
(4/17, 0/11, 0/55, 78 held, 59/83) — do not read the figures above as a reproduction you
can check with today's command.

Each guard alone has a hole the other closes, and neither hole is hypothetical. Without
the attribution leg only 6 of 17 conflicts are caught, because nothing types a REPORT
(`report-002/003/007/009/010/020` are all `held`). Without the continuity guard the
attribution leg reaches 12 but WRITES FOUR FALSE ALARMS on `#15645`'s own classes
(`continuity-001/005/009/010` — marker scope, inflection, and contraction twice): it
mints NANDs over pairs where one statement says nothing changed. The merged tree has the
continuity guard's 10/10 replacements, the attribution leg's 12/17 catches, and NEITHER
side's false alarms — which is the whole reason the two guards are kept together, and the
reason the order between them is stated in `_triage_one` and pinned by
`TestTheTwoGuardsCompose`, whose third row is a pair BOTH legs could take. (The first two rows
of that class only prove the legs coexist: reversing the arms leaves them — and this eval —
green, measured, so the order needs the overlap row to be tested at all.)
⛔ **The WALL CLOCK is a range for the same reason and a wider one** — the same `llm`
COMMAND has measured 38 s and 140 s across runs on this box without any code change (and 113 s
on a later one), so the table's `48-52 s` is a range for the MERGED-CORPUS runs it reports and
NOT a bound on the command. Read it as "the runs this row summarises", not as "how long the
mechanism takes". The CALL COUNTS and the INPUT-token counts were identical in every run **of the
three-round decider rows** (72 / 31,779 Jev and 72 / 10,359 chat-model), and the priced cost
rounds to the same figure at 5 dp — quote those. ⚠️ The SINGLE-SHOT escalate row is the
exception, for a structural reason stated under the table: it can ask fewer pairs when the
provider answers nothing, so its `calls`, `held` and priced cost all move. ⛔ The COMPLETION-token
count is NOT fixed: it moves by a few units between runs (measured on the pre-`#15646`
corpus, `llm` 137, 139, 141, 141, 143 out for a fixed 12,501 in), which is why the
per-pair figure below quotes
it as a small range rather than a constant. ⛔ The per-pair figures below are the ones
that REPRODUCE this table's `cost USD` at the published rate book; quote them, not a
per-run token count, so the two cannot drift apart (`#15652` review 11).

⛔ **These numbers REPLACE the ones this file carried before `#15629`, and the
reason is the issue: the old harness called its own controller.** It ran
`check_pair` plus a private Jev question and never touched the mechanical band, the
closed-choice rung's 3-round rule or the escalation rung. Its `deterministic 31/41`
and its `+ rung 38/41` measured a LOOKALIKE of the product — which is also why it
reported "no model catches 0 of 11": the product's mechanical band catches FIVE of
them with no model at all (a stated denial, the arithmetic leg) and the state leg
catches all ten replacements. ⛔ `#15646` moved the catch count again, and the reason
is the same discipline one layer further out: the ATTRIBUTION leg decides six of the
seventeen conflict-labelled pairs the band could not, so the no-model path now catches
TWELVE of seventeen.

The columns, so they cannot be read as more than they are:

- **caught** — a `want: conflict` case recorded as a contradiction or as an
  incompatibility the numbers proved; **replaced** — a `want: replace` case
  recorded as a supersession; **false alarm** — a `want: nothing` case that wrote
  anything (contradiction, constraint or supersession). The two failures are
  counted apart and never averaged.
- **held** — NEITHER deterministic guard decided AND no rung answered. Holding
  writes nothing, which is correct-but-uninformative on a `want: nothing` case and
  a MISS on the others.
- **cost** — `reported` is the vendor's own charge; `priced` is this repo's
  `token_rates` row applied to the MEASURED tokens, because the DeepSeek-direct
  route reports no charge. Jev reports TOKENS, not money (31,779 input tokens for
  72 calls across 24 pairs), so its cost is left unpriced rather than invented.
- **the per-capture figure**: 24 ambiguous pairs cost 72 calls (3 rounds each; the WALL
  CLOCK varies by tens of seconds, not a few — the same `llm` COMMAND spans 38-140 s on
  this box with no code change, and a later run measured 113 s, which is why the row above
  quotes `48-52 s` for the merged-corpus runs it summarises rather than a bound; the
  COMPLETION-token
  count varies by a few units — this head read `llm` 10,359 in / 122 and / 124 out across
  runs. `calls` and `input_tokens` did not move WITHIN this corpus: 72 / 10,359 chat-model
  and 72 / 31,779 Jev on every run here. (⛔ An earlier cut of this bullet still quoted the
  pre-merge run's `87 / 12,501`, which is 29 pairs, not the 24 this corpus produces.)
  ⛔ An earlier cut of this parenthetical said "wall clock varies by a few seconds …
  the counts do not", which understated the wall clock by ~25× and contradicted the
  range published 30 lines above: the same half-fix this bullet records for the
  token count had not been applied to the clock).
  Per ambiguous pair that is 1,324 Jev input tokens (`31,779 / 24`) or 432 in / ~5 out
  chat-model tokens (`10,359 / 24` = 431.6, rounded; ⛔ not the 431 the pre-merge 29-pair
  run gave — `12,501 / 29` = 431.1 truncates to the same integer, which is why this figure
  is written as the division) — measured **$0.000062/pair** for the chat model at the
  priced row (`0.00148 / 24` = `$0.0000617`, rounded above to six places), and the basis is this
  corpus's own pair count, so the per-pair figure and the row cannot drift apart — and for
  Jev a token count rather than a price.
  - **The escalate rung is a third of that**, and it is the shape the capture flag
    arms: 24 pairs → 24 calls, 3,453 in / 40 out tokens, `$0.000495` priced =
    `$0.0000206` per pair. Ten ambiguous pairs cost about **$0.0006** with the
    3-round decider and **$0.0002** with the single-shot escalate.

⚠️ **`jev+llm` is IDENTICAL to `jev` on this corpus, and the reason is structural,
not a missing wire:** Jev answered every pair that reached it, so the escalation
rung was never consulted. The escalate slot only matters where the closed-choice
rung DECLINES (3 rounds without 2-of-3 agreement), which the corpus does not
provoke. That is the honest reading of the row — do not read it as "escalation
adds nothing".

⚠️ **`conflict-003` was the one contradiction the RETIRED matcher could never catch**
("vendor A is cheaper than B" / "vendor B is cheaper than A"): its restatement test
compared the two answers as SETS, so the reversal was invisible and the pair was typed
`neutral` before any rung was asked. ⛔ THAT IS NO LONGER TRUE AT THIS HEAD, and reading
it as true is how the deleted band gets re-added: Guard 1 is ORDERED now, so a model-less
run HOLDs the pair (writes nothing, and is scored a MISS), and an armed run puts the
four-way question to it —
`tests/test_14198_hybrid_seam.py::TestTheIdentityGuardIsOrdered::test_an_opposite_comparative_REACHES_the_model` is the
pin.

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

- **The no-model path is not empty — and no longer wide.** RETIRED MATCHER: 12 of 17
conflicts, all 10 replacements, no false alarm. AT THIS HEAD: **4 of 17 conflicts, 0 of
11 replacements, 0 false alarms** (the 4 are the arithmetic leg's provable pairs; a
supersession is a model's judgement now). The `#14924` finding stands as history — the
band `#14924`'s audit said was absent from real captures was a missing FLAG, not a
missing capability — but the CURRENT no-model row in the table above is the one to read.
- **One mechanism-agnostic reference point is still the eval's to record, not to fix.**
  `conflict-003` ("vendor A is cheaper than B" / "vendor B is cheaper than A") WAS
  pre-empted by the retired matcher's set-equality restatement test, so no rung was ever
  asked under any mechanism. ⛔ AT THIS HEAD it is not: Guard 1 is ORDERED, so a
  model-less run HOLDs the pair (`--mechanism none` measures `got=held`, a MISS) and an
  armed run asks the four-way question
  (`TestTheIdentityGuardIsOrdered::test_an_opposite_comparative_REACHES_the_model` is the
  pin).
- ⛔ **RETIRED — describes `#15646`'s matcher; decides NOTHING at this head.** The
  attribution leg USED TO decide the hedge/report class, with no model and before any
  rung. It types each claim — a hedge asserts nothing; a statement whose
  subject is a source and whose predicate is REPORTED CONTENT is a claim about THAT
  source's content, carrying the source's identity — and then decides:

  | pair | verdict | why |
  |---|---|---|
  | report vs direct claim (`report-001`, `report-005`) | `nothing` | the world cannot contradict what a source said |
  | two VOICES disagreeing (`report-004`, `report-011`) | `nothing` | both reports can be true; a person is not a record |
  | one source contradicting itself (`report-003`) | `conflict` | one source, one slot, two values — a QUANTITY, so this row needs no resolved-identity declaration: the same sentence with two place names depends on the scope band's answer vocabulary (measured: `neutral`/`scope`), which is a property of the case's declaration, not of the leg |
  | two authoritative RECORDS (`report-002`, `report-007`, `report-009`, `report-010`, `report-020`) | `conflict` | the `#14924` ruling: two sources disagreeing is a conflict, never a replacement — even when the later one says "now". ⛔ A NAME value needs BOTH identities RESOLVED by the graph (`values` in `cases.json`, carried onto the pair's `names`); a capital letter is not evidence of two identities |
  | an OWNER named with a PREPOSITION or in a RELATIVE CLAUSE (`report-022`, `report-023`, `report-024`, `report-025`) | `nothing` | `a report by X` / `the report from X` / `the audit by the tenants` / `the report X saw` names a WITNESS. ⛔ The record-ness is read from the phrase's HEAD, not from "a record noun appears somewhere in it" — the four spellings were each measured writing a NAND between two people's accounts |
  | a COMPATIBLE value pair — containment, an alias (`report-026`, `report-027`) | `nothing` | *Lisbon IS in Portugal*, *Lisboa IS Lisbon*: both records can be true. ⛔ These two abstain because neither value is a RESOLVED identity, not because the leg understands containment — see the WRITE residual below |
  | two VOICES from one company (`report-012`) | `nothing` | an affiliation is not the identity: `Alice from Acme` and `Bob from Acme` are two sources |
  | a swapped ATTRIBUTE, or an OBJECT (`report-008`, `report-015`) | `nothing` | "effective"/"safe" and "pays Alice"/"pays Bob" can both hold; a name is a value only in a LOCATIVE frame, and a value must be TYPED |
  | a PASSIVE report with no source (`report-014`) | `nothing` | "the office is said to be …" reports reported content; with no source identity there is nothing to compare |
  | one source STATING A CHANGE (`report-013`, `report-017`) | `replace` | *logic contradicts, state supersedes* — the state leg owns this pair, and the leg defers to it, even when two mentions spell the document differently |
  | a differing PERIOD / YEAR / IDENTIFIER inside the content (`report-016`) | `nothing` | different times do not compete (`period-001`'s own rule), and a value is the clause's TAIL — not any differing token |
  | an OWNER named in the source phrase (`report-018`, `report-019`) | `nothing` | `Alice's statement` / `the statement by Alice` names an owner, not a document class — two witnesses are two voices |
  | a change argument on the EARLIER side (`report-021`) | `nothing` | the state leg is directional, so the leg records nothing rather than letting a rung call a temporal update a conflict |
  | a source denying its own content (`report-006`) | `conflict` | the CONTROL — and it is decided by the LOCALISED-REFUTATION band before the leg is reached, which is the band's authority staying intact |

  The measured effect on this corpus is stated as a before/after for the NO-MODEL row,
  because that is the only row whose two sides need no credential: `none` **6→12** caught,
  `0→0` false alarms, `63→31` held, the attribution leg forced `False` against enabled
  on the SAME 83-case corpus. ⛔ The ARMED rows have no before/after here (#15652 review 21):
  the two branches that merged produced two incompatible sets of them on corpora that no
  longer exist at this head, and a before/after across different case sets is not a
  measurement. What IS measured for them at this head is the AFTER column of the table
  above — every armed row was re-run on the merged 83-case corpus on the authoring lane's
  box, where the credentials resolve (⚠️ no committed run artifact and no host name in the
  record: see the provenance paragraph under the table for why a box without keys cannot
  verify an armed figure). For the cross-guard question use the same-corpus three-way
  table, which needs no credential at all.
  ⛔ **The remaining two false alarms are the aesthetic pairs**, and they are correct
  under the owner ruling below; the attribution leg does not touch them, and neither does
  any mechanism. ⚠️ Known residuals of the leg, stated rather than discovered later, most in
  the SAFE direction (a miss) — but **not all of them: the WRITE classes are listed below and
  each one is measured**, so do not read this sentence as "nothing here can move EP". A
  MULTI-token value (`third floor` /
  `second floor`) shifts the clause around the value and abstains; a name value the graph
  has NOT resolved is not typed at all, so an all-lower-case transcript (ASR output) of
  `report-002`'s pair abstains — as does any place name the batch never resolved; ⏐ **and an intra-phrase preposition makes one MISS that used to be a conflict** (measured): *"the 2024 lease about the tower says the rent is 1000."* / *"the 2026 lease about the tower says … 1200."* typed two RECORDS before the review-19 fix and was a conflict; the phrase is read WHOLE now, its head word is the preposition's object (`tower`, not a record noun), so the source is a VOICE and two voices record nothing. Declared because it loses a genuine two-record conflict, in the safe direction — `_source_class` abstains on an unrecognised head rather than guessing record-ness; a source
  in a POSTPOSED clause (`…, Alice said`) is not typed at all — a
  frame with no reported content behind it reports nothing — ⛔ **and that one is a MISS only
  while no rung is armed: the pair reaches the rung, which is free to write** (measured, see
  write residual 5); and a predicate behind a
  **clause separator** is refused (`_CLAUSE_SEPARATORS`), so
  `"the 2024 lease, which was signed in March, says …"` is not typed: when the OTHER side is
  typed the pair then reads as report-vs-assertion and records nothing (a MISS, and the rung
  is NOT asked — stated because an earlier cut of this line claimed the opposite); a plural-noun homonym (`X notes that …`, `the claims process`) is not a predicate
  either; `may` is not a hedge word because it is also the month; and the hedge read is
  LEXICAL and anywhere in the statement, so `"the report says the vendor could not deliver"`
  loses its denial to the word `could`; and the CHANGE-MARKER DEFERRAL reads BOTH sides,
  not only `b` (`report-021` pins the earlier-side ordering: with no refutation cue AND no
  marker on `b`, a marker on the EARLIER side does not defer — it is answered by the
  earlier-side arm, `neutral`; where `b` carries a marker too the pair still defers, and that
  is the ordinary temporal update, not a hole in this rule), which is the state leg's own
  pre-existing breadth (#15630 residuals (i)/(ii)), not a new read.
  ⛔ **FIVE OF THESE ARE A WRITE, not a miss, and are named rather than left to be discovered:**

  1. **Two RESOLVED identities that are compatible** — a pair of names the graph HAS resolved,
     whose CONTAINMENT or ALIAS relation the graph does not hold, is a slot swap to this leg.
     Measured, each with the two identities the pair actually names (⚠️ the set matters: the
     value must be a *resolved* name, so naming the wrong two leaves the pair abstaining):

     ```text
     known_names={'lisbon','portugal'}
       "The 2024 lease says the office is in Lisbon." / "… is in Portugal."
       → contradiction, writes_nand=True        (containment: Lisbon IS in Portugal)
     known_names={'lisbon','lisboa'}
       "The 2024 lease says the office is in Lisbon." / "… is in Lisboa."
       → contradiction, writes_nand=True        (one identity, two spellings)
     known_names={'lisbon','porto'}               (the control)
       either pair above → neutral, writes_nand=False
     ```

     Closing it needs a place/alias vocabulary or the graph's own containment edge — neither
     is in this PR — and the `_slot_swap` name arm now refuses any value the graph has not
     resolved, which is why `report-026`/`report-027` (undeclared values) abstain. ⚠️ A
     capture batch that resolves two compatible place names will still write a NAND; the fix
     is an identity/containment read in `_value_kind`, not a wider noun list.

  2. **A BARE PRE-MODIFIER owner** — an owner read in three spellings (possessive,
     preposition, relative clause) is not read in a fourth: *"The tenant audit says the rent
     is 1000"* / *"The landlord audit says the rent is 1200"* → `contradiction`,
     `writes_nand=True` (measured; the phrase's head is `audit`, a record noun). Closing it
     needs a possessive/agent read on a pre-modifier, not a wider noun list.
     ⚠️ And one spelling still reaches this class THROUGH an intra-phrase preposition:
     *"Alice per the lease said the rent is 1000."* / *"Bob per the lease said … 1200."* →
     `contradiction`, `writes_nand=True` (measured; both phrases type as `record`, because the
     owner arm reads `by`/`from`/`of` and no arm reads `per`). #15652 review 18 lifted the nine
     prepositions OUT of the backward source stop set — that fixed `about`/`after`/`with`/
     `before`/`via`/`into`/`over`/`under` (`report-029`/`report-030` pin two of them), which had
     cut the source at the preposition and written a NAND between two WITNESSES; `per` is left
     as the one spelling that still lands in this list.
     ⚠️ And a SENTENCE-INITIAL participle whose clause head the leg cannot read absorbs its
     clause into the identity. What survives signal (c) is a preposition the AGENT set
     deliberately does not carry: *"Recorded today **regarding** Alice the lease says the rent is
     1000."* types `recorded today regarding alice the lease` (measured on this tree and on the
     pre-arm tree, `874a93da30` — ⛔ not today's `origin/main`, which merged an earlier version
     of this arm as `0916465ecf`). ⛔ **THAT CLASS IS NOT "MERELY UGLY", and an earlier cut of this line said it
     was.** It keeps BOTH halves of the write class this issue exists to stop:

     - **a WRITE, not a miss**: *"Recorded today regarding Alice the lease says the rent is
       1000."* / *"… concerning Bob … 1200."* ABSORBS the clause into the identity
       (`recorded today regarding alice the lease` / `… concerning bob …`) and records a
       `contradiction` — a NAND between two witnesses;
     - **the rung hole**: *"Recorded today regarding Alice the office is in Lisbon."* /
       *"… concerning Bob … Porto."* answers `None`, so an armed decider writes through it.

     Both reproduce before the arm (`874a93da30`), so neither is a regression of it; both are
     measured on this tree and recorded on **#15685**. ⛔ The adverb-before-AGENT spelling an earlier cut
     of this line used as the exemplar (*"recorded clearly by Alice …"*) is CLOSED by signal (c)
     and pinned plainly — no `xfail` — by
     `test_an_adverb_before_the_agent_does_not_write_between_two_witnesses`. ⛔ And the same
     abstention loses a SAME-AGENT contradiction, which an earlier cut of this line claimed was
     preserved: `Recorded by Alice the lease says the rent is 1000.` / `… 1200.` answers
     `neutral` here and `contradiction` with `writes_nand=True` before the arm (measured; same
     for `recorded clearly by Alice …` and the interposed `recorded today through Alice …`).
     The arm reads the agent as proof the participle heads its OWN clause, so one agent is
     indistinguishable from two — the price of never writing between witnesses, and declared in
     the residual list below. What still contradicts is the NON-participle frame
     (`Alice said the rent is 1000.` / `… 1200.`) and the attributive spelling
     (`Recorded minutes say …`). Closing what is left needs a structural read of the
     participle's own clause, the blast radius that also leaves residual 5 with #15667.

  3. an apostrophe-less OWNER whose name does not end in `s` (`"Alice report says …"`) is
     still read as a record, because that arm keys on the plural `s` that ASR emits and
     dropping the key would read every compound noun (`the audit report`) as an owner;
  4. the 2-character minimum in the tokenisers drops a one-digit IDENTIFIER, so two DIFFERENT
     sections/documents normalise to ONE source identity and the slot-swap arm then calls the
     result a self-contradiction (measured), and — the direction that matters on this issue —
     two different WITNESSES whose identifier is one character collapse the same way:

     ```text
     "Tenant 1 said the rent is 1000." / "Tenant 2 said the rent is 1200."
       → contradiction, writes_nand=True     (source `tenant` / `tenant`, no rung armed)
     "J. Smith said the rent is 1000." / "K. Smith said the rent is 1200."
       → contradiction, writes_nand=True     (source `smith` / `smith`)
     ```

     ⚠️ The WITNESS spelling is the one this issue exists to stop, and it is declared here
     rather than fixed because the minimum lives in the shared tokenisers (`_TOKEN_RE`), not
     in this leg: widening it re-identifies every source in the corpus, and every location a
     `1`/`2` is significant. A pronoun subject is NOT in this class — it was typed as
     `said the lease` (the earlier verb carried INTO the identity) and is closed in
     #15652 review 19 by the `_CAUSE_UNSTATED` anonymous arm in
     `tortoise/connection_dispatch.py`: an unstated subject is an UNIDENTIFIED source,
     never a frame to keep scanning past. A POSSESSIVE pronoun is closed by the same
     review from the other side — the forward frame used to skip it as an article, so
     *"According to his lawyer …"* / *"… her lawyer …"* typed ONE identity (`lawyer`) and
     wrote a NAND between two witnesses; the possessor now stays in the phrase.

     ```text
     "The lease says section 1 rent is 1000." / "The lease says section 2 rent is 1200."
       → contradiction, writes_nand=True     (two sections, one identity, two quantities)
     "The lease says section 1 rent is 1000." / "The lease says section 2 rent is 1000."
       → neutral, writes_nand=False          (the control: same quantities do not compete)
     "The report says appendix 1 is complete." / "The report says appendix 2 is complete."
       → neutral, writes_nand=False          (⚠️ NOT a write: an untyped word pair abstains)
     ```

     ⚠️ The write needs a TYPED value behind the dropped identifier — a pair that differs only
     by the identifier is a miss, and an earlier cut of this line implied otherwise
     (`report-016`'s class; the tokenisers are pre-existing).
  5. **A POSTPOSED source clause** (`"The office is in Lisbon, Alice said."` /
     `"The office is in Porto, Bob said."`) — `_attribution_frame` refuses the frame when a
     clause separator precedes the predicate, so BOTH sides are untyped, the leg returns
     `None`, and the pair goes to the rung. **With a decider armed this is a NAND between two
     witnesses' reports — the exact class this issue exists to stop** (measured on the
     production path with a decider armed: `contradiction`, `rung=jev`, `writes_nand=True`,
     decider asked). It is pre-existing rather than introduced here — the pre-change path
     handed the pair to the rung for the same reason — and it is filed as **#15667** rather
     than folded in: reading a frame whose reported content PRECEDES it changes what the typer treats
     as `core`, which is the one edit that can turn a typed assertion into a report. The
     `none` arm cannot see it (`held`, no write), which is why the `none` row does not
     cover it;
     `tests/test_14924_nand_constraint.py` carries it as an `xfail(strict=True)` against the
     behaviour that SHOULD hold.
  6. **A SENTENCE-INITIAL reporting participle that heads its own clause** (`"Recorded in
     March, the lease says the rent is 1000."` / `"… 1200."`) — the participle clause is not
     part of the subject, so the statement is typed as an UNIDENTIFIED source and the pair is
     `neutral` (measured). ⛔ **EVERY COMPARISON IN THIS RESIDUAL IS AGAINST A PRE-ARM TREE,
     `874a93da30` — A COMMIT ON `main` BEFORE THIS ARM — AND `origin/main` IS NOT THAT BASELINE
     ANY MORE:** #15679 merged into `main` as `0916465ecf` carrying an EARLIER version of this
     arm, so `main` now answers like this head does on the spellings below (measured, 0
     differences on the 84-pair grid in the last bullet). Read `main` below as "the tree before
     the arm", never as "today's default branch", or the residual looks like a loss measured
     against itself.
     It is a MISS, never a write, and it is deliberate: for THIS spelling
     the alternative reads the source as `recorded in march the lease` — a verbal clause inside
     the identity, so one record is given one slot's two values and the pair WRITES a NAND with
     no rung armed (measured on the pre-arm tree). ⚠️ The `Recorded by Alice; …` pair collapses
     by a DIFFERENT mechanism, and the difference is the AGENT: when the backward window keeps
     the participle clause the identity CONTAINS the agent, so two witnesses type as two
     DIFFERENT identities (`recorded by alice the lease` / `recorded by bob the lease`) and the
     pre-arm tree answers `neutral` (measured) — the clause inside the identity SEPARATES them.
     That tree
     writes that pair only where the phrase is long enough that the six-token window drops the
     clause entirely and types the SHARED noun phrase on both sides (`the very detailed
     quarterly finance lease`), which is what makes two witnesses one record. Either way the
     first-token arm abstains instead, and the spelling-specific costs are below. The
     discriminator is POSITIONAL and reads THREE signals: (a) the FIRST token after the
     participle — a preposition or an auxiliary there means the participle heads a clause of its
     own (`recorded in March`, `recorded per Alice`, `recorded by Alice`), and no agent is
     required for that; (b) a clause separator anywhere before the next reporting predicate
     (`Recorded, the lease says …`); (c) an AGENT preposition (`by`/`through`/`via`/`per`)
     anywhere in that span — NOT the auxiliaries, which open a clause only as the FIRST token and
     are otherwise the record's own predicate (`Recorded minutes WILL say …` is
     `recorded minutes`, pinned). A preposition INSIDE the subject noun phrase is NOT enough —
     `recorded minutes of the meeting say …` is attributive and still contradicts (pinned),
     which is why the scan does not read the whole table.

     ⚠️ THIS COSTS THE SIBLING SPELLINGS TOO, where the adjunct belongs to the PARTICIPLE
     rather than to a noun: `Recorded for the board, the minutes say the rent is 1000.` /
     `… 1200.` and `Recorded as annex 4, the report says …` / `… 1200.` answer `neutral` here,
     where the tree BEFORE #15679 contradicted — it typed `recorded for the board the minutes` on
     both sides, and `annex the report` for the second (the `4` is dropped by the two-character
     minimum). ⛔ AND (a) ALONE CARRIES THEM: drop the preposition half of the heading set and
     the COMMA-FREE spelling — `Recorded for the board the minutes say the rent is 1000.` /
     `… 1200.`, `neutral` here too — goes back to `contradiction` with a NAND between the two
     `recorded for the board the minutes` identities, measured; the comma spellings are then left
     to (b), whose own unique shape is `Recorded, the lease says …` (pinned, no preposition after
     the participle at all). So neither signal can be dropped without opening one spelling, and
     the agent-set narrowing touched only (c), which fires on none of them. A MISS, never a write:
     every SEALING exit is the anonymous frame, and these spellings are pinned in that direction in
     `tests/test_14924_nand_constraint.py`. ⚠️ The arm's OTHER exit — the ATTRIBUTIVE decline — is
     no guarantee in the other direction: it can type and contradict (`recorded minutes for the
     audit say …`) and it can also harvest nothing and leave the pair to the rung (`Recorded today
     the office is in Lisbon.` / `… Porto.` → `None`, measured here and on main) — the same
     pre-existing rung hole residual 2 declares. Separating an adjunct from a clause heading is
     the structural read of the participle's own clause (#15667).

     ⛔ (c) IS NOT REDUNDANT WITH (a): with (a)+(b) alone, `recorded today by alice the office
     is in lisbon` / `… bob … porto` answers `None` — the RUNG hole an armed decider can answer
     with a NAND, which is the row this whole arm was opened for — and `Recorded today through
     Alice the lease says …` / `… Bob …` types two identities and writes. All four set members
     are pinned PUNCTUATION-LESS (#15652 review 23/24, measured).

     ⚠️ RESIDUALS, declared rather than implied closed — four, and they pull opposite ways:
     · the AGENT set costs its own attributive shapes, because those four prepositions also
       head a noun's adjunct: `Recorded minutes by the auditor say the rent is 1000.` /
       `… 1200.` is one record with two values and answers `neutral` (as do `… through the
       agency`, `… via email`, `… per the audit`). A MISS, and the trade is the one this leg
       makes everywhere else: the first-token-only read leaves the RUNG hole above, which can
       WRITE, where this can only miss.
     · AND IT COSTS THE SAME-AGENT CONTRADICTION, which an earlier cut of this block claimed
       was preserved (`one agent stating two rents still contradicts`):
       `Recorded by Alice the lease says the rent is 1000.` / `… 1200.` answers `neutral` here
       and `contradiction` with `writes_nand=True` on the pre-arm tree (measured; same for
       `recorded clearly by Alice …` and `recorded today through Alice …`). The arm reads the
       agent as PROOF the participle heads a clause of its own, so one agent is
       indistinguishable from two — a MISS, and the flip side of never writing between
       witnesses. The NON-participle frame and the attributive spelling still contradict
       (`Alice said the rent is 1000.` / `… 1200.`; `Recorded minutes say …`), both pinned.
     · an interposed word followed by a preposition OUTSIDE the agent set keeps BOTH failure
       modes of residual 2, not just the write — measured on this tree:
       `Recorded today regarding Alice the lease says the rent is 1000.` / `… concerning Bob …
       1200.` → `contradiction` with sources `recorded today regarding alice the lease` /
       `… bob …` (the participle clause ABSORBED into the identity, not an attributive read of
       `recorded minutes`), and `Recorded today regarding Alice the office is in Lisbon.` /
       `… concerning Bob … Porto.` → `None`, which is the RUNG hole an armed decider writes
       through. The agent set cannot grow to cover it without taking the subject-NP shapes
       above. Recorded on **#15685**; closing either one needs the structural read of the
       participle's own clause that also leaves residual 5 with #15667.
     · signal (b) cannot tell a clause-closing separator from one INSIDE the subject noun
       phrase, and the cost is every separator-bearing subject NP — measured on this tree:
       `Recorded (2024) minutes say the rent is 1000.` / `… 1200.` and `Recorded minutes,
       2024, of the audit say …` answer `neutral`, while the pre-arm tree answers `contradiction`
       (main's identities: `recorded 2024 minutes`, `recorded minutes 2024 of the audit`).
       Same for the comma-only spelling this residual pins: `Recorded, the very detailed
       quarterly finance lease says …` answers `neutral` here, and ⛔ the `recorded in march
       the lease` reason quoted above does NOT apply to it — main types the CORRECT noun
       phrase (`the very detailed quarterly finance lease`) and records a TRUE contradiction,
       so on that spelling the arm's cost is a lost contradiction, not an absorbed identity.
       ⚠️ The boundary between the two is `_SOURCE_MAX_TOKENS`, not the punctuation: main
       absorbs the participle for every shorter phrase (`Recorded, the lease says …` →
       `recorded the lease`, `Recorded, the very detailed quarterly lease says …` →
       `recorded the very detailed quarterly lease`) and reads the NP correctly only where the
       phrase alone fills the six-token window, so there is no length-independent rule to
       narrow to — measured on the pre-arm tree (`874a93da30`) at four phrase lengths.
       The trade is measured over an 84-pair sweep whose grid is stated here so it can be
       re-run: 4 participles (`Recorded`, `Reported`, `Filed`, `Submitted`) × 7 separator
       spellings (comma or semicolon immediately after the participle; comma, semicolon or
       dash after an interposed `today`; a parenthetical `(2024)`; the appositive comma of
       `Recorded 2024, of the audit …`) × 3 tails (`the lease says the rent is …`, `the office
       is in …`, `… but the term is five years`), each pair the same shape with one value
       flipped. On that grid the PRE-ARM tree answers `contradiction` 24 times (all 24 writing
       a NAND), `None` 28 times and `neutral` 32; with signal (b) removed THIS tree gives exactly
       the same distribution — 0 differences on all 84 — and with it in place 58 are `neutral`.
       So (b) changes 26 answers: 12 that `main` records as a contradiction become a MISS, and
       14 that `main` leaves to the rung (`None`) become `neutral` — the arm's benefit, and the
       only side of it that can WRITE.
  ⛔ A hedge does NOT outrank a state change: the deferral runs first, so `"the limit is
  roughly 24 hours"` / `"the limit is now 4 hours"` still SUPERSEDES — the hedge rule only
  decides the pairs no change argument claims.

⚠️ **Two of the false alarms are LABEL questions, not mechanism errors.**
"The service is fast" vs "the service is slow" and "the design is elegant" vs "the
design is cluttered" are recorded as conflicts. The owner ruling — relayed onto #14924 as
[comment 7364246808](https://github.com/daniel-ospina/tortoise/issues/14924#issuecomment-7364246808) and its
[boundary correction 7364569946](https://github.com/daniel-ospina/tortoise/issues/14924#issuecomment-7364569946),
not left in a chat — is that aesthetic judgements are *encoded requirements*: subjective,
and still critical for a founder handing autonomy to agents. Under that reading these two
are **correct**, so an armed row's recorded false alarms on these two ARE these
pairs, not errors — rather than carrying them as wrong. ⛔ They are NOT the only false
alarms any mechanism records: the `llm-escalate` row records more and the count moves
between runs, and the report-class alarms on the PRE-`#15892` `production` shape were
`report-005` / `report-014` — both **CLOSED** at the shipped head (`0/3` on each shape,
`0/6` overall; see the by-class table above), so the recurring extra alarm on the armed
`labelled` row is `report-015`, not
these two. On the shipped head the single past-belief over-write alarm is
`polarity-001` — the reversed-order update `report-021` is CLOSED where the direction is
DECLARED (`#15835`'s gate; an undeclared or mis-declared direction is still prompt credit — see
the by-class table's own scoping) and is no longer one of them. See the by-class UNION table
above, which is the record;
this sentence is a pointer, not a figure.

⛔ **The ruling's boundary, carried here so a lane applying the guard cannot over-extend
it:** it does **not** reach hedges, reports of what someone said, or vague-vs-precise
pairs — those stay `nothing` — and it does **not** license a stock-phrase list. It changes
what counts as CORRECT in this eval, and only for judgements of quality: specifically
`subjective-003` ("fast" / "slow") and `subjective-004` ("elegant" / "cluttered"). The
other two `subjective-*` cases are unchanged — `subjective-002` is a fact against a taste
and remains `nothing`. The labels have been left as written rather than quietly
edited to match the mechanism; changing them is a decision, and it is recorded here.

⛔ **A guard bug, not a model bug, hid the quantifier case in the OLD harness — and
⛔ measuring the real path shows the model-only band closes it, while the closed-choice slot
does not.** For *"all vendors on the list are cheap"* / *"vendor A is not cheap"*
(`conflict-004`) the decider answers `act: "denies"` — correctly — and the controller then
returned `nothing` because a same-topic signal was read as a different-thing signal. A DENIAL
is a denial whatever the granularity. ⛔ **What the shipped path does with it, measured:**
under `--mechanism none` it is `held` (`verdict: "held"`, `rung: "held"`) — one of the `none`
row's **78 held**, NOT one of its **4 catches**; under `--mechanism llm` the closed-choice slot
answers `neutral`, which is also a miss. The ARMED shipped configuration
(`llm-escalate`) does answer it — `contradiction` on the `escalated` rung, and this pair is
not among the shipped row's failures in any run recorded above — so the blind spot this
paragraph used to attribute to "the shipped band" is the CLOSED-CHOICE band's, and the
escalate rung is what closes it. An earlier cut claimed the band decided it with no model at
all; that reading was wrong, and it is corrected here rather than deleted because a reader
re-deriving this file will assume it.

## `source_of_truth`

Per item, in its `why`. Collectively: the owner ruling and the correction comment on
issue `#14924` (logic contradicts, state supersedes; a replacement needs standing; two
sources never replace each other), and the standard three-way attack distinction used
by the argument-structure work (rebut / undercut / undermine).
