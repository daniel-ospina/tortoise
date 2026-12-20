---
title: "#15629 armed — the escalate rung measured on the REAL captured population"
type: evidence
domain: platform
doc_status: live
created: 2026-12-10
subjects.team: epistemic-team
aboutSubjects: Tortoise memory graph, claim-relations decision, escalate rung, NAND precision
aboutObjects: "#15629, #14924, #14911, TORTOISE_S3_DISPATCH_ESCALATE, evals/claim-relations"
ownedBy: epistemic-team
---

# `#15629` — does arming the escalate rung re-introduce the audit's spurious contradictions?

**The question the eval corpus cannot answer.** `evals/claim-relations` is 83 hand-written
cases. A mechanism can score well on it and still write a NAND on every pair a REAL capture
forms — which is what `#14911`'s audit measured about the old lexical path: of the **94**
operators the two after runs' counter counted, **90 were spurious** (`#14924`). Arming a model
rung on the default path is only defensible if it does not bring that class back.

## The answer, and it splits by population — read both halves

The audit holds TWO populations, and the probe replays both. They must not be added together,
because the second one is not a capture:

- **`dispatch` (94 rows, 90 spurious · 4 legitimate): the operators the counter counted.** These
  are the rows the "90 of 94" baseline is about, and each carries the `subject` identities the
  capture had resolved.
- **`graph_only` (37 rows, 11 spurious · 26 legitimate): operators the read-back held that no
  dispatch decision accounts for.** The audit recorded **no `subject`** for them, so this probe
  pairs them on the eval's own placeholder identity (`«»`) — the same shape
  `evals/claim-relations` uses for a case that declares no rule.

**1. On the COUNTED population — the one the 90-of-94 baseline grades — arming writes no
contradiction at all.** `llm-escalate` writes **0 NANDs and 0 supersessions** there, resolving
**73 of the 75 abstentions to `neutral` and holding 2**: **0 of the 90 spurious**, and 0 of the 4
legitimate ones. The audit's failure class is **not** re-introduced on the population the audit
graded. `jev` does write **3 spurious NANDs** in the same cells.

**2. Every write the armed default makes — all 4 in the run committed here — lands on the
`graph_only` rows.** There it writes **3 of the 26 legitimate** operators and **1 of the 11
spurious** ones. The spurious write is this pair (`after-run1`, `T-mitigation`, subtype
`qualification`):

```text
A: The onboarding-causes-churn claim is weaker than it sounds because the churn figure
   covers only the first quarter and excludes the migrated cohort entirely
B: Slow onboarding causes customer churn: every account that reached value inside a week
   renewed, and every account that took a month did not
```

The audit graded that pair `qualification`, and it is right to: a claim *weakened* by a statement
about the coverage of its evidence can co-exist with the claim. The rung calls it a
contradiction. **That is a wrong write, and it is the price of arming** — stated here rather than
argued away.

⚠️ **It is also the number that MOVES between runs, and the audit wrote that dispute THREE
times.** `after-run1` wrote it in two wordings — the second puts the churn-figure clause first and
ends "…the onboarding-causes-churn claim is weaker than the sentence suggests", with a
byte-identical `B` — and `after-run2` wrote it again with the sides **reversed**. So the probe has
**three** `graph_only` rows of one dispute available to it, so it can reach 3. ⚠️ **Observed, and
only ONE run is committed:** in the run recorded here the armed default wrote **1**; three earlier
runs of the same command wrote **2**. The counted population's 0 was **0 in all four**, and `jev`'s
3 counted ones were **3 in all three of its runs**; the `graph_only` spurious cell is the only one
that moved (1–2 of the 3 available, always this dispute). A single-shot rung with no 2-of-3 vote
answers non-deterministically, exactly as `evals/claim-relations` documents for the same slot —
which is why the range is stated with its run count rather than as a bound.

⚠️ **And the honest limit of half 2, which is why the two halves are not merged into one rate:**
those rows carry no identity, so the triage had nothing to key on and the placeholder is the whole
of the evidence. A real capture supplies resolved entities; whether the rung writes that pair in
that setting is **not determined by this probe** — it is not evidence that it would, and it is not
evidence that it would not.

## Result — per class and per population

`none` = the shipped decision path with no model (the pre-`#15629` behaviour, and what `=0`
restores). `llm-escalate` = the SHIPPED DEFAULT from this change. `jev` = the opt-in decider.

### The counted population — `dispatch`, 94 rows

| class (audit label) | `none` | `llm-escalate` (default) | `jev` |
|---|---|---|---|
| **a** stated alternative — n=4 | 0 written · 4 neutral | 0 written · 4 neutral | 0 written · 4 neutral |
| **c** spurious — n=90 | 0 written · 15 neutral · **75 held** | **0 written** · 88 neutral · 2 held | **3 NAND** · 85 neutral · 2 held |

### The `graph_only` population — 37 rows, no recorded subject

| class (audit label) | `none` | `llm-escalate` (default) | `jev` |
|---|---|---|---|
| **a** stated alternative — n=26 | 0 written · 23 neutral · 3 held | **3 NAND** · 23 neutral | 3 NAND · 23 neutral |
| **c** spurious — n=11 | 0 written · 7 neutral · 4 held | **1 NAND** · 10 neutral | 1 NAND · 10 neutral |

### Class (c) across both populations, by the audit's own subtype

| subtype | `none` | `llm-escalate` | `jev` |
|---|---|---|---|
| `agreement` (n=78) | 0 written · 61 held | 0 written · 2 held | **1 NAND** · 2 held |
| `qualification` (n=4) | 0 written · 3 held | **1 NAND** · 0 held | **1 NAND** · 0 held |
| `reason` (n=10) | 0 written · 7 held | 0 written · 0 held | **2 NAND** · 0 held |
| `unrelated` (n=9) | 0 written · 8 held | 0 written · 0 held | 0 written · 0 held |

## The number that decides the ship

⛔ **The `jev` column below is NOT reproducible from the current tree.** It records what
`--mechanism jev` did under the RETIRED wiring (`classify_decider`, 2-of-3 self-consistency, no
Stage-2 confirm — hence `240 calls` = 80 pairs × 3 rounds). `#15834` changed `--mechanism jev` to
build `s2_decision_seam.dispatch_decider` (1-shot `nli_choose`, `confirms_on_write=False`) with no
escalate slot, so `connection_dispatch._ask` now returns `held` for every
`contradiction`/`replacement`: **`jev` writes zero NANDs here and spends ~80 calls, not 240.**
The `none` and `llm-escalate` columns are unaffected. The re-measured matrix — including the
`post-fix` and Stage-2 arms — is in `evals/claim-relations/README.md` §"Jev Stage-1 + Stage-2
Confirmation Matrix"; re-run `replay.py --mechanism jev` to replace this column rather than reading
it as current.

| configuration | spurious written, **counted** (of 90) | spurious written, `graph_only` (of 11) | legitimate written (of 30) | spend on this population |
|---|---|---|---|---|
| `none` (pre-`#15629`) | **0** | 0 | 0 | free |
| **`llm-escalate` (armed by default)** | **0** | **1** (one dispute; 1–2 across runs) | 3 (all `graph_only`) | 80 calls, $0.00199 |
| `jev` (opt-in) | **3** | 1 | 3 (all `graph_only`) | 240 calls, unpriced |

**The trade, stated as arithmetic rather than as a slogan.** `none` abstains on **82** pairs (75
counted + 7 `graph_only`) and writes **nothing** — 0 spurious, 0 legitimate. The armed default
turns those 82 abstentions into **4 writes (3 legitimate, 1 spurious), 2 holds and 76 `neutral`
resolutions** (the 49 pairs `none` already resolved `neutral` stay `neutral`, so the whole
population reads 4 written · 2 held · 125 neutral). It is a real gain in decisions and a real cost
in precision, and the precision cost is **confined to the rows with no identity evidence**.

**Why `llm-escalate` and not `jev`:** on the counted population `jev` writes 3 spurious NANDs where
the armed default writes none, in every run of either; on `graph_only` the two are identical (3
legitimate, and the same 1–2 spurious rows). Jev also needs a credential a customer box may not
have, and is unpriced here.

⚠️ **The audit recorded that dispute three times, and the probe's two counters can only see
content.** `after-run1`'s two wordings share a byte-identical `b`; `after-run2`'s row has the sides
reversed, with a third wording. `written_spurious_pairs` is a dedup of the written rows on
`(a, b)`, so it equals the row count whenever the written rows differ in wording and COLLAPSES when
two of them are byte-identical (the audit itself has such duplicates: 101 class-c rows are 97
distinct content pairs, `alias-02` appearing four times) — what neither counter can see is the
GRAPH's count, which would hold **one** false contradiction here. Carry the ROW count (the audit's
own convention), state the dedup, and do not present the pair count as the graph's.

## Reproduce

```bash
# every configuration in the table above — needs BOTH a chat-model key and a Jev credential
uv run python docs/evidence/15629-armed-capture/replay.py

# the two that need no Jev credential (what most boxes can actually re-run)
uv run python docs/evidence/15629-armed-capture/replay.py \
    --mechanism none --mechanism llm-escalate

# no model, no key at all — the pre-#15629 baseline
uv run python docs/evidence/15629-armed-capture/replay.py --mechanism none
```

The machine-readable result of the run this document reports is `replay-result.json`, committed
beside this file. Its spend meter lives with the probe (`docs/evidence/15629-armed-capture/`
`replay.py::_Meter`), because the `evals/claim-relations` harness moved to the private
`premise-labs` repository; a capture that costs money still reports it the same way.

⛔ **A configuration whose credential does not resolve is REFUSED (exit 2), never scored as a row
of zeroes.** Both rungs fail closed on a missing key, and a probe that printed the no-model
baseline under a model's name would be the defect `#15629` exists to remove — which is also why the
all-three invocation above needs the Jev credential: without it, it prints the refusal and writes
no table.

## What this does NOT measure

- **Whether the two `graph_only` writes would happen in a real capture.** Those rows carry no
  identity, so the probe pairs them on a placeholder; a capture with resolved entities gives the
  triage more evidence, and the outcome there is unmeasured. This is the single largest limit of
  the result above, and it is why the counted population's zero is stated separately.
- **The 37 `graph_only` operators' provenance.** The probe says what the triage would do with those
  pairs, not whether the writers that produced them were right.
- **Class (d)** is empty in the audit population, so the constraint arm is untested here (the eval
  corpus covers it: `conflict-041`).
- **Candidate generation is held fixed** at the production generators, with two rows per batch —
  the same shape the eval uses, and not the same shape every capture has.
