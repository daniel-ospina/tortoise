---
title: "#17491 — Stage-1 NLI disagreement triage funnel (AD-2), benchmarked"
type: evidence
domain: platform
doc_status: live
created: 2026-12-28
subjects.team: epistemic-team
aboutSubjects: Tortoise memory graph, claim-relations decision, Stage-1 NLI triage gate, Stage-2 batched verification, dispatch COGS
aboutObjects: "#17491, AD-2, #16069, #16099, #15635, #15958, #14924, docs/evidence/14911-nand-audit/nand-classification.json"
ownedBy: epistemic-team
---

# `#17491` — cost-bounded Stage-1 NLI triage funnel

**The decision.** **AD-2** (`1a2b48fb6c5-be328b63678f`, CONCLUDED) places a
calibrated cheap **Stage-1 NLI gate** in front of batched **Stage-2** frontier
LLM confirmation so continuous multi-source reconciliation stays inside
Tortoise's `<$9/mo total COGS` goal, with `<= $2.50/mo` reconciliation budget
per active power workspace. The shipped flag `TORTOISE_S3_DISPATCH_STAGE1`
defaults ON and an explicit `=0` restores the pre-#17491 shape.

## What was built

- `tortoise/stage1_nli_gate.py` — three-band calibrated gate
  (`Stage1Bands`: `auto_pass_min=0.86`, `propose_min=0.80`, `min_margin=0.15`):
  - **auto-pass** confident `neutral` / `entailment` → rung `stage1`, zero LLM
    calls;
  - **propose** confident `contradiction` / `replacement` → skip the Stage-1
    LLM ask and go straight to **batched Stage-2 confirmation**
    (`confirm_batch`, with the `#15835` direction gate and Decision-A `KIND:`
    gate);
  - **escalate** uncertain band → batched Stage-2 triage
    (`ask_batch`/`confirm_batch`, `#16069`; no flat call cap per `#4010`).
- `connection_dispatch.triage_pairs(..., stage1=...)` / `_ask_many`:
  staged proposals are confirmed in bounded 5–15-pair batches (never written
  unconfirmed), auto-passed verdicts carry `stage1` metadata and rung `stage1`,
  and `stage1_auto_pass` / `stage1_proposed` / `stage1_escalated` / `stage2`
  counts ride the receipt.
- `extractor_v2`: builds and wires the gate by default when a model rung is
  armed (not when both rungs are off, so the `=0` band-only escape hatch stays
  held-only).
- `s2_decision_seam.nli_stage1_scorer`: optional cheap hosted Stage-1 backend
  over the existing `nli_scores` probability distribution.
- **Graceful deterministic fallback**: when the optional ONNX runtime / model
  artifact (or `sentence-transformers`) is absent, the gate uses a calibrated
  deterministic classifier and discloses `degraded: true` + `degraded_reason`.
  It auto-passes **near-restatement entailments only**, escalates every
  conflict signal (negation asymmetry, update marker, numeric/date mismatch,
  antonym pair, high-overlap competing values), and **never proposes a mutating
  label** — exclusivity stays a model/constraint inference, never a lexical XOR
  (`#14924`). Guard 1 (ordered identity) and Guard 2 (arithmetic constraints)
  still run before the gate.
- **Spend attribution**: local inference is recorded as decision counts (free,
  `local: true`, `calls: 0`); a paid Stage-1 backend's calls/tokens/charge roll
  into `stats["llm"]` under `by_stage["dispatch_stage1"]` beside Stage-2's
  `dispatch_escalate` (`#15635`, `#15958`).

## Measured result — public reproducible benchmark

Run with `uv run python tools/stage1_funnel_benchmark.py` (machine-readable
output in `benchmark-result.json` beside this file). The proprietary
`evals/claim-relations` suite moved to the private `premise-labs` repository
(`#16910`), so this public proxy covers a deterministic **500-pair multi-source
messy fixture** (neutral / entailment / contradiction / replacement ground
truth) plus the public **131-row real-capture NAND audit corpus**
(`docs/evidence/14911-nand-audit/nand-classification.json`). Every pair goes
through the production `triage_pairs`, `llm_choice.as_escalate` and
`stage1_nli_gate` code paths.

| metric | baseline (pre-Stage-1 single-pair) | funnel (Stage-1 + batched Stage-2) |
|---|---|---|
| frontier calls on 500 pairs | **650** (500 asks + 150 mutating confirms) | **75** |
| call reduction | — | **88.5 %** (target `>= 80 %`) |
| contradiction + supersession F1 | **1.000** | **1.000** |
| false-NAND count | **0** | **0** |
| Stage-1 auto-passes (deterministic fallback) | n/a | 50 (near-restatement entailments) |
| funnel tokens | — | 120,000 in / 11,400 out (priced from `token_rates`) |
| funnel cost | — | **$0.01999 / 500 pairs** |

**Monthly COGS projection** (stated scenario: 2,500 captures/month × 20
candidate pairs/capture = **50,000 pairs/month**, fixture scaled ×100):
**$2.00/month**, against the **`<= $2.50/month`** reconciliation budget and the
`<$9/mo` total COGS goal.

**Audit corpus replay (131 rows).** The deterministic fallback escalated all
131 rows (class a: 30 escalated; class c: 101 escalated), wrote **0 NANDs** and
recorded **0 false NANDs** — conservative on the real captured population; the
batched Stage-2 path is what delivers the call reduction when the fallback
escalates, and the optional ONNX / hosted Stage-1 backends add the auto-pass
win for semantic non-conflicts.

## Limits, stated

- The local ONNX / `sentence-transformers` Stage-1 model path is **not**
  measured live here: this minimal box has neither `onnxruntime` nor a model
  artifact, which is the documented fallback environment. The calibrated
  routing (auto-pass / propose / escalate bands) is tested with injected
  probability distributions; the seam backend is tested with a fake transport
  and rolled up through `rollup_dispatch_spend`.
- The synthetic 500-pair fixture is a reproducible public proxy, not the
  private hand-written `evals/claim-relations` corpus; a run on the private
  suite should be compared per-run with the `#15629` README rows.
- The monthly projection depends on the stated 50,000-pairs/month power-workspace
  scenario; it scales linearly with pair volume.
