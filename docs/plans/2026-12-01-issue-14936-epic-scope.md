---
title: "Epic scope — operating-model extraction, with an eval proving it (#14936)"
type: planning
domain: capability
doc_status: draft
created: 2026-12-01
updated: 2026-12-01
ownedBy: epistemic-team
subjects.team: organisation-design-team
aboutObjects: "#14936, S1_TMPL, memory_granularity, eval, ax_write_eval"
aboutSubjects: tortoise-extractor
governingAgreement: "#14936"
---

# Epic scope — operating-model extraction, with an eval proving it

**Stage:** 3 of 6 (Scope). **Gate:** decisions settled against the record (§9).
**Inputs:** Align (its Appendix logs a review cycle per round, every one returning findings, all fixed) · Research brief · the 150-row ladder · the measured S1 prompt.
**Review status:** every cycle is fully dispositioned and logged in §11 — cycle 1 (scope reviewer 13
findings + duplication/architecture reviewer 6), cycle 2 (convergence re-review, 15 findings), cycle 3
(second convergence re-review, 9 findings + 1 VGATE failure), and the later post-hoc rounds at this PR's
head. **Cycle 2 overturned one of cycle 1's conclusions** — the pack-content permission was
overstated and item 5 is now split (5a in, 5b to a reopen of `#11081`).

---

## 1. Scope Boundaries

### In Scope

1. **Reuse the extraction-quality instruments that already exist** — `tools/ax_write_eval.py` (scores a
   written graph against a **frozen** gold and emits `KIND-MISSING`, i.e. lost evidence), its
   `eval/how-to-use-tortoise/step1/inputs.json` gold (**ten business-domain inputs**, frozen 2026-10-22),
   `tools/kind_eval.py`'s gold schema (provenance, calibrate/holdout split, pre-registered build gate),
   and `tools/longmem_eval/sweep_granularity.py` — ⚠️ **discipline only**: its sweep axis is `chunk_turns`
   (the deferred `#14927` lever), so it lends the pre-registered-grid / deterministic-winner *pattern*, not a
   granularity ablation that already runs (§7.1).
   **⛔ Do not mint a fifth gold format.** Extend the existing contract.
2. **A granularity-specific scoring driver** on top of (1): a **cost-asymmetric** loss whose headline is
   **lost evidence (1 − recall of A-class items)**, with a pre-declared **minimum detectable effect** and
   **document-level paired** unit of analysis.
3. **Arm isolation** — frozen baseline · **(a)** core example-set de-bias only · **(b₁)** the **word swap**
   (*"logistics"* → a neutral term, everything else held fixed — Research assumption 5b's cheapest
   discriminator, and the S1 evidence names the mechanism) · **(b)** pack durable/ephemeral wording only ·
   **(a+b)** · **(c)** a **single-variable** S1 output-cap control. Each arm varies exactly one thing.
   ⚠️ **(b₁) exists because it was silently folded into (b)** in an earlier draft, which made the cheapest
   test of the stated mechanism impossible to run on its own.
4. **The core example-set de-bias** — `S1_TMPL`'s `OPERATIONAL KNOWLEDGE` examples span **one** domain
   (coding: `bash`, `setsid`, `pytest-timeout`, fractal fields). Replace/extend so the class includes
   non-coding instances. **Keys on nothing** — not source type, not pack.
5. **The pack durable/ephemeral content edit — split in two, because the ruling divides it.**
   - **5a (in scope, permitted):** restate each document-armed pack's `memory_granularity` so the
     **durable/ephemeral rule** admits the coordination classes the packs currently file as *"logistics"*
     — `approval`, `assignment`, `meeting`. This is *"text stating the domain's policy"*, the ruling's own
     protected example. **It writes prose into a declaration that already ships**
     (`ontology.memory_granularity`); it adds no machinery.
   - **5b (OUT of this epic — the reopen half):** an **approval/hand-off step list** and a
     **role → responsibility partition**. The ruling names *"a call's action items"* as forbidden prompt
     text *"whichever pack declares it, and however the pack names its domain"*, so this is a recorded
     decision this epic may not reverse. **The reopen of `#11081` is OWED and NOT YET FILED** (verified
     2026-12-07: `#11081` carries no reopen for it and no separate issue exists), with the ladder as its
     evidence; the epic proceeds without it and does not block on it.
   - **No arming caveat applies today:** `extraction.sourceTypes` has **zero production callers**
     (`#11628`, open), so every pack loads regardless of its declared list and 5a fires on documents now.
     ⚠️ That changes the day `#11628` arms the predicate — see §7.4 (iv) — and Plan must note the dependency.
6. **The axis decision** (§2): **per-pack domain policy + a source-independent core.**
7. **A coding-session regression control** with its **own** annotated A set — the session contract must not
   degrade. This is a *dev-session* control, **not** agent traces.
8. **Render-mode coverage** — every arm is measured under **both** `verbose` and `compact` render, because
   the compact path gates pack granularity on a **fixed** dev/product-strategy trigger list (§7.4).

### Out of Scope

- **Agent traces** — owner: *"agent traces would be a different pack or maybe a different product than
  tortoise."* Excluded; item 7 is dev sessions, not traces.
- **Per-source prompt text** — forbidden by the recorded decision (2026-11-10). Deferred to a **reopen of
  `#11081`**. Not built here.
- **The per-shape label channel (A1)** — declared, **not** built, and **surfaced to the owner (§9
  **D7**)** rather than foreclosed. It is the option that could accommodate the medium-specific differences §2
  concedes.
- **Chunk / context-window tuning (`#14927`)** — deferred. It appears only as a **turn-split** question if
  the capacity control shows the cap binds (§7.4); *not* as a tuning target.
- **Migration, backfill, re-extraction of existing graphs.**
- **The write-time gate's thresholds** (`S2.2b` VET/DISCARD, `S6a` EMBED-DECISION) — the research says the
  *durable* fix lives here; changing it here would confound the arms. Deferred, named in §10.
- **The storage/volume levers** (`#4899`) — opposite direction on the same variable.
- **Any UI, admin surface or per-tenant configuration.**

### Boundary Rationale

**The cut follows one principle: this epic delivers a *measurement* plus the two cheapest *content*
changes the measurement can adjudicate.** Anything that changes the *mechanism* is forbidden, premature,
or confounded — and a confounded run cannot tell the owner which lever worked.

**Second principle: reuse before building.** Four extraction/gold instruments already ship. The epic's
job is to add the *question* (granularity under cost asymmetry), not a fifth harness.

**Third: the eval must be able to FAIL.** An eval whose pass condition is "the prompt changed" is a
ritual.

## 2. The axis — settled, with the argument

**Question (owner, relayed):** *"we can organise per document source but perhaps is more per-pack?
(core+packs)"* — while **`#14936`'s body records the opposite**: *"The change is per source class — a
document-shaped variant selected by what the source is, not a replacement of the session one."*

**Decision: PER-PACK (domain) policy, plus a source-independent core. Per-source prompt text is out.**

### 2.1 The argument

1. **The measured defect is domain-shaped, not source-shaped — and it is a GRANULARITY defect at the rule
   level, which is the half the ruling permits.** What is missing is *"no pack's durable/ephemeral rule
   declares the coordination classes (`approval`, `assignment`, `meeting`) durable; four packs file them as
   *logistics*"* — a statement about `venture`/`agent-ops`/`pm`, not about "documents". A source-keyed
   contract would still have nothing to say about them. **This is the load-bearing point, and it is
   deliberately stated at the RULE level:** the stronger form (*an approval/hand-off step list and a role →
   responsibility partition*) is **5b, deferred to a reopen of `#11081`** (§1 item 5, §9 D2/D3) — the ruling
   names *"a call's action items"* as forbidden content. **The epic fixes the rule and measures it; it does
   not build the phrasebook.**
2. **The permitted axis is per-pack, but the carve-out is about CONTENT, not about the declaration site — and this was overstated here.** The ruling's own words, quoted in full rather than in halves:

   > ⚠️ **The carve-out is about CONTENT, not the declaration site — and this matters, because "declared for a
   > *domain*" distinguishes nothing.** Every pack hint in the schema is declared per pack, and a pack *is* a
   > domain … What this rule does **not** reach is text stating the **domain's policy** — `memory_granularity`'s
   > durable/ephemeral rule, a `valueGate` keep/drop list. What it **does** reach is text that tells the
   > extractor how to read **this kind of source** — a meeting's speakers, **a call's action items** — and that
   > is prompt text keyed on the source type whichever pack declares it, and however the pack names its domain.
   > (`docs/architecture/EXTRACTOR-V4-ARCHITECTURE.md` §"What a source type may NOT vary", at `origin/main`)

   **⇒ Two of the three edits are inside the ruling and one is not, and the boundary runs through item 5:**
   - **Inside:** the **core example-set de-bias** (keys on nothing), and a pack's
     **durable/ephemeral rule** — the exact text the ruling names as protected.
   - **Outside:** a pack declaring an **approval/hand-off step list** and a **role → responsibility
     partition**. Those tell the extractor how to read a document's actors and steps — the ruling's own
     forbidden example is *"a call's action items"*, and it says *"whichever pack declares it, and however
     the pack names its domain"*. **This half is not adoptable inside this epic.** Its route is a reopen of
     `#11081`, argued there with the ladder as evidence — and the ladder is exactly what that reopen needs.
   - **Per-pack is still the correct axis** — it is the only axis that can carry a durable/ephemeral rule at
     all, since the core is source-independent. What changes is **how much of item 5 is inside it.**
3. ⚠️ **Narrowed in review — the earlier claim was too clean.** I wrote that *"a fact's durability is a
   property of the domain, not of the medium"* and that shape *"does not change the granularity rule"*.
   **That is overstated, and this document's own tests refute it:** E2E-3's noise set (version history,
   tool-invocation logs, repeated headers) is **document-shaped** — a transcript has no analogue; and in a
   transcript *who said it and whether it was ratified* is **medium-derived**, so *"a proposal voiced in a
   meeting"* and *"a decision in a signed document"* legitimately differ in keep-worthiness. **The accurate
   claim is two-part: the durability verdict for a given fact is a domain property; the ephemeral/noise
   set is partly shape-dependent.** That is why the per-shape channel (A1) is surfaced (§9 **D7**)
   rather than declared unnecessary.
4. **The strongest counter-argument, stated plainly:** `#14936`'s recorded scope says per-source, and a
   document *is* a different reading problem from a conversation — headings and sections vs speakers and
   turns. **That difference is real, and it is partly a granularity difference (point 3).** It does not
   carry the *decision*, because the defect we measured is a missing domain class, and because the
   permitted axis cannot express a source difference without a reopen.
5. **This reverses `#14936`'s recorded scope sentence, and the reversal is already authorised by the
   record, not inferred by the lane.** The body's per-source mechanism is *forbidden* by the 2026-11-10
   ruling; per-pack is the **only** mechanism left standing that does not require a reopen. The owner's
   own relayed words (*"we can organise per document source but perhaps is more per-pack? (core+packs)"*)
   point the same way. **⇒ No owner decision is outstanding here** — see §9.

### 2.2 What each axis would change

**Nothing is implemented by this document** — it is planning output, and every status cell below says what
Plan would edit, not what has been edited.

| axis | status | what it carries | why |
|---|---|---|---|
| **core (source-independent)** | **Plan edits here** | the `OPERATIONAL KNOWLEDGE` example set, de-biased to span domains | keys on nothing → cannot violate the ruling; external evidence says example distribution is the strongest lever |
| **per-pack (domain)** | **5a in scope; 5b deferred to a reopen** | the **durable/ephemeral rule**; 5b's step-list and role-partition declarations are **not built** | the ruling protects *"the domain's policy — `memory_granularity`'s durable/ephemeral rule"* and forbids text telling the extractor how to read *this kind of source* — so the rule is in and the step list is out |
| **per-shape (labels/units)** | **deferred (§9 D7)** | a shape label (`actor · step · hand-off · rule · decision · rationale`) steering the shared prompt | permitted by the ruling's constraint 1; genuinely different from `kind` (`KindClassifier` is the existing per-item label channel); needs its own design |
| **per-source (prompt text)** | **excluded** | — | forbidden; route = reopen `#11081` |

### 2.3 Position: what the per-pack policy must do to have a chance

In the rendered prompt the pack block sits in the **first third** (its offset moves with the pack glob order
— see the S1 evidence file), the durable permission at **75.1 %**, and the
prohibition **last at 83.2 %** — an eight-point margin. External evidence says models are biased toward
the end of the context. **⇒ The measurement is required precisely because position may defeat the policy.**
If arm (b) alone loses to baseline, the finding is *"content is not enough, the arrangement must change"* —
a Scope-relevant fact, not an eval failure.

## 3. Customer Value Map

| Scoped capability | User-visible value |
|---|---|
| Cost-asymmetric scoring on the existing gold instruments | The team can *see* what a change costs in missed knowledge before shipping, instead of hearing it as a user complaint |
| Single-variable arm isolation | The next change is **aimed**: the owner knows whether wording, examples or capacity moved the number |
| Core example-set de-bias | An agent asked "how does our approval process work?" answers from **any** source shape, not just from a session |
| Pack durable/ephemeral **rule** edit (5a) | A captured business document yields the approval step, **its owner** and its authority as durable memory **because the rule stops filing them under "logistics"** |
| *(deferred — reopen `#11081`, not built here)* the step list and role→responsibility partition (5b) | Would give the rule a *shared vocabulary* for those steps rather than relying on the model's own phrasing |
| Coding-session regression control | Agent-session memory quality does not silently degrade as a side-effect of tuning for business sources |
| *(internal, declared as such — not user-visible)* render-mode coverage | Prevents a "result" that is an artefact of which prompt renderer ran |

**Count: 5 user-visible capabilities + 1 declared internal control.** In-scope item 1 (reuse existing
instruments) and item 6 (the axis decision) are **enablers**, not capabilities: they are unmapped here on
purpose and marked in §1 as enabling. *(Review caught two internal rows smuggled into a
"user-visible value" column; the axis-decision row is now an enabler and the internal one is labelled.)*

## 4. Complexity Ratings

| Axis | Rating | Rationale |
|---|---|---|
| **UX** | **low** | No new surface; the user-visible change is answer quality. |
| **Architecture** | **high** *(raised in review from medium)* | The eval carries the epic: gold contract, annotators, four arms, render coverage, determinism, power, and a **shared** `_stage_cap` trap. That is the largest and riskiest surface. |
| **Ontology** | **medium** *(lowered in review from high)* | The boundary is explicitly *"extend the prose policy, do not invent kinds"* — no `ONTOLOGY.md` change, no new kind, no consumer. The kinds already exist (`agent-ops:rule`, `venture:actionItem`, `pm:card`, `product-strategy:requirement`). A `high` rating with no ontology artifact in scope has nothing to anchor to. |
| **Accessibility** | **low** | No UI. |

## 5. Axis Research Notes

> **Findings date:** 2026-12-01 · **Provenance:** Research brief §Tech Stack + §Assumptions Register, plus
> three measurements taken this stage. **No new external queries** — both `medium+` axes are covered by the
> brief at sufficient granularity for a boundary decision, so this is a **justified skip** per the
> shared-research dedup rule.

**Architecture (high).** Boundary question: *"does the fix need a new mechanism, and can the eval be
built on what ships?"* Answered: (i) **no new mechanism** — three seams exist (`memory_granularity`,
`_pack_hints_text`/`valueGate`/`promptFragments`, and the unwired `sourceTypes`); (ii) **no new harness** —
`ax_write_eval.py` + `kind_eval.py` + `longmem_eval/` + `battery/` already carry gold contracts and
measurement-posture guards; (iii) **the code facts and dependencies bound the design** — `_stage_cap` is shared across S1
*and* S2/S4, so an S1 cap change moves the S2/S4 cap in the opposite direction, and the compact render gates
pack granularity on a **fixed** dev/product-strategy trigger list for *every* namespace. ⇒ Boundary:
reuse + one scoring driver + explicit render and cap controls.

**Ontology (medium).** Boundary question: *"can the missing class be named in existing vocabulary?"* The
operating-model unit (activity + role + decision right + hand-off + rule + outcome) maps onto existing
kinds; `memory_granularity` is free prose constraining none of them. ⇒ Boundary: **extend the prose policy,
do not invent kinds** — a kind nothing consumes is write-path noise.

**UX/Accessibility** are `low`, below the gate's `medium+` threshold, so they need no note.

## 6. High-Level E2E Test Cases

### E2E-1: A coordination step survives as a durable memory

**Given:** a business architecture document containing an approval hand-off (who approves, in what order,
with what authority), ingested with a pack whose durable/ephemeral **rule** (5a) admits those classes.
⚠️ **This case tests the RULE, not 5b's phrasebook** — it asserts the hand-off survives as durable, not that
it is emitted in a declared step-list shape (§1 item 5b is deferred). ⚠️ On `agent-ops`: it declares
`sourceTypes: [conversation]`, which is a **dependency** — every pack loads today because `#11628` has not
armed the predicate, so `agent-ops` works now and would stop being selected once `#11628` lands.
**When:** the extractor runs end to end.
**Then:** the hand-off is present as a durable item naming the actor and the step.
**And:** it is **not** merged into a single summary sentence with the surrounding narrative.

### E2E-2: The same fact yields the same verdict from a different source shape

**Given:** the same approval hand-off delivered as (i) plain text, (ii) markdown, and (iii) a chat
transcript.
**When:** the extractor runs on each.
**Then:** the durability verdict for the hand-off is the **same** in all three.
**And:** any divergence is reported as an axis failure, not smoothed over.
**⚠️ Scope of the claim:** this tests **one fact's** verdict stability. It does **not** establish set-level
invariance, and it does not refute §2.1 point 3 — the transcript arm is **inspection-only** (no ladder
source is a transcript, so it has no scored gold).

### E2E-3: The noise classes are still filtered

**Given:** a business document containing version history, a tool-invocation log, and repeated headers.
**When:** the extractor runs.
**Then:** none of those become durable items.
**And:** the run reports its E-capture rate, so over-retention is measured, not assumed away.
**⚠️ Declared:** this noise set is **document-shaped**; a transcript has no analogue. That is a known limit
of the axis, not a bug (§2.1 point 3).

### E2E-4: A process split across sections is recovered as one process *(a CONTROL, not a capability test)*

**Given:** a document where a process's trigger is in one section and its escalation terminal condition in
another (the ladder's `P2` shape — rows `P2a · S1 §3 WF-2` for the trigger and `P2b · S1 §6.7` for the
terminal; `P2c · S1 §2 UJ-2` is a *restatement* of the terminal, not the trigger).
**When:** the extractor runs.
**Then:** **both halves are present**.
**And:** an edge or relationship between them is asserted — **a single observable outcome**, not "either
one process or two related items".
**⚠️ Labelled a control:** relatedness needs structuring, which is out of scope, so this test guards against
regression; it does not claim the capability.

### E2E-5: Changing **only** the example set moves a business hand-off

**Given:** the same business document as E2E-1, with **nothing changed but `S1_TMPL`'s example set**.
**When:** the extractor runs (arm (a)).
**Then:** the hand-off appears where baseline dropped it.
**And:** the improvement is attributable to arm (a) alone. *(Review caught that the highest-leverage lever
had no case of its own and was tested only through the aggregate metric.)*

### E2E-6: The coding-session path does not regress

**Given:** a representative agent coding session **annotated into the gold set** (§7.1), with commit
hashes, test counts, PR numbers and tool calls.
**When:** the extractor runs with the changed example set and packs.
**Then:** the session's A-class items (decisions, cause-effect lessons, root causes) are still captured.
**And:** the process mechanics are still excluded — the session contract is untouched and this proves it.

### E2E-7 *(was E2E-6)*: An arm that drops what baseline kept FAILS *(relative, not absolute)*

⚠️ **Moved to a scoring unit test, because it asserts a property of the scoring code, not an end-to-end
behaviour.** The rule it encodes is §7.3 criterion 2 — **relative to baseline**, not the absolute *"a run that
drops A-class items fails"* (baseline itself drops them; that is the defect under repair). Count: **6 E2E
cases + 1 scoring unit test**, not 7 E2E cases.

## 7. The eval's design

### 7.1 Substrate, sources and gold — reuse, don't mint

| element | design |
|---|---|
| **harness** | **`tools/ax_write_eval.py`** scores a **written graph** against a **frozen** gold and emits `KIND-MISSING` = lost evidence. ⚠️ **It cannot consume the chosen substrate directly:** its unit of input is a graph record (`record --db` / `score --db --graph <graph.json>`), and `extract_session_v2(..., sdk=None)` **writes no graph** — it returns a `payload`. **⇒ The driver scores `payload` emissions directly; `ax_write_eval` contributes its matching/verdict logic and gold contract, NOT its `record`/`--graph` path.** The alternative (run a real `sdk`) is rejected because it drags in the `#1727` replay guard and makes repeats non-independent (see `repeats` below). |
| **gold contract** | **`tools/kind_eval.py`**'s schema (provenance, calibrate/holdout split, pre-registered build gate) — the contract the new driver conforms to. A **fifth format is forbidden**. |
| **granularity ablation** | ⚠️ **`sweep_granularity.py` does not sweep what this epic sweeps.** Its granularity axis is `chunk_turns ∈ {1, 2, 4}` (the `#14927` axis this epic defers), its metric is `evidence_recall@10` over turn points, and `_select_winner` returns `None` in deterministic mode (*"the selection metric is knob-insensitive"*). **⇒ Copy its DISCIPLINE (a pre-registered grid, a deterministic winner rule, a `NOT MEASURED` marker), not its sweep.** Do not claim an existing granularity ablation runs. |
| **source set (primary)** | ⚠️ **Two defects in the earlier version, both fixed here.** (1) The ten `eval/how-to-use-tortoise/step1/inputs.json` inputs are **143–440 characters each** — every one is *under* `_SOURCE_TRANSCRIPT_CAP` (8000), so each always ships its raw transcript to S2/S4 and the **cap** path cannot produce the defect — **cap-proof, not filter-proof**: S2/S4 still run `ANTI_ROUTINE_EXCLUSION` (§7.6), which can delete what S1 rescued. The three ladder sources are 55k/492k/85k chars, so **nothing sits between the two regimes.** ⚠️ **Direction corrected:** the measured **9/50 carry a transcription block**, and the block is emitted only when `len(text) <= _SOURCE_TRANSCRIPT_CAP` — so **9/50 are under-cap and ~41/50 are over-cap (no block)**. An earlier revision called the 9/50 "over-cap", inverting the finding the epic rests on. **⇒ The source set must state a rendered-length requirement: at least one real document OVER 8000 chars (the regime the epic exists for) and one UNDER it as a labelled control.** (2) The ten-input gold is a **layer/kind classification gold** ("a subject vs an event"), not an A-class operating-model gold — **⇒ reuse it as a FORMAT reference, not as the A-class gold.** Sources end to end: the ten inputs + the three ladder sources **+ the over-cap document + the under-cap control**. |
| **gold set** | the ladder's 65 A rows as **seed**; **≥1 non-decision-dense business source annotated *into* the gold set** (A9 — otherwise the gate reproduces the ladder's own bias); a **held-out** source annotated **blind**; a **coding session** annotated with its own A set (E2E-6). The ten-input gold is **not** counted as A-class gold (above). |
| **fixtures named per E2E case** | Five E2E cases assume sources this table did not contain — **four fixtures, since E2E-1 and E2E-5 share onedocument**. **⇒ Author or name them, before Plan** — E2E-1/E2E-5: *a business architecture document with an approval hand-off*; E2E-2: *the same hand-off as plain text, markdown and a chat transcript*; E2E-3: *a document with version history, tool-invocation logs and repeated headers*; E2E-4: *a document whose trigger and terminal condition sit in different sections*. Without this, test-design discovers four cases share a document that does not exist. |
| **annotator** | a **second annotator** on a stratified subset, agreement reported. ⚠️ **This alone does not break circularity** — see §7.5. |
| **route** | **pin `TORTOISE_SESSION_EXTRACTOR`** (the capture path diverts to `_extract_session_llm` under `m2`) and prefer the direct substrate **`extract_session_v2(..., sdk=None)`** as `tools/extractor_cost_measure.py` already does (documents as one user turn, no graph writes). ⚠️ Its **declared limits** apply: one turn ⇒ one EDU ⇒ one chunk, and an empty S3 makes S4 input a floor. |
| **repeats** | ≥3 per arm per source. ⚠️ If the SDK wrapper is used instead of the direct substrate, the **#1727 replay guard** (`session_existed and not retry_failed_capture` ⇒ zero extraction) means repeats need distinct session ids **and** each writes a graph — so the repeats are neither free nor independent. Use the direct substrate. |
| **render** | every arm under **both** `verbose` and `compact`. |

### 7.2 The loss function — two gates, stated

**Two things are computed, and only one decides:**

- **`recall(A)` — the decision metric.** Each A item is exactly one of **kept / dropped / fragmented /
  merged**; only **kept** counts toward recall. **Dropped, fragmented and merged all count as lost.**
- **A cost score — reporting only**, for ranking arms:
  `cost = C_FN·(dropped + fragmented + merged A) + C_FP·(captured E)`, with `C_FN >> C_FP`.

**⚠️ Repriced in review.** An earlier draft priced `MERGED A` at `C_FP/2` — *less than one captured E* —
while E2E-1 explicitly forbids merging. Merging is a **loss of the item as a fact**, so it is priced with
the other losses. The earlier draft also left the cost score and criterion 2 contradicting each other
(the score allowed trading an A for many E's; criterion 2 forbids any A loss). **Resolution: criterion 2
governs accept/reject; the cost score is reporting-only.** Those are the two gates.

**Headline metric in the report: `lost_evidence = 1 − recall(A)`.** ⚠️ **The cost score is NOT a headline**
— an earlier draft said it was, in the same section that names two different *"deciders"*. **Settled: TWO
gates, not one governor** — criterion 1 (effect, on `lost_evidence`) and criterion 2 (no-regression, per item);
the cost score reports only.

**⚠️ Why not precision/recall alone:** external evidence is explicit that plain metrics mislead under cost
asymmetry — plain and cost-weighted metrics disagreed on the best system in **55 %** of reanalysed studies,
and the accuracy-best system lost **63.3 %** of relevant items. **A plain F1 eval would very likely read
green with the bug intact.**

### 7.3 Acceptance criteria

**Unit of analysis: the DOCUMENT, paired across repeats.** ⚠️ Not the item: items within a document are not
independent draws, and the ladder's 65 A rows sit in **3 documents** (A = 17 / 30 / 18), so the effective n
is **3 sources, not 65 items**.

**Pre-declared minimum detectable effect (MDE) — required before the first run.** One item is 1.54 pp
overall (5.9 / 3.3 / 5.6 pp per source), so *"strictly better"* is satisfiable by a **single item**. The MDE
must be stated as a **document-level paired** effect with a pass rule, e.g. *"≥3 A items recovered on ≥2 of
3 repeats, with non-overlapping repeat ranges"* — the exact number is §10 item 1 and must be set
**before** measurement.

| # | criterion | verdict |
|---|---|---|
| 1 | `lost_evidence` for arm (a+b) is better than baseline **by at least the pre-declared MDE**, document-paired, across ≥3 repeats with non-overlapping ranges — **and it must hold on the blind, held-out source, which is GATING and not a footnote (§7.5)** | required |
| 2 | **No arm drops any A-class item in the baseline reference set, in ANY repeat.** A single-repeat drop fails the arm — the asymmetry is not amortised over repeats, because a stochastic drop is exactly the failure mode this metric exists to catch. ⚠️ **The reference set is the UNION of A items baseline kept in ANY of its repeats** (baseline is itself stochastic, so "kept" varies). Union is the conservative choice: it makes the gate stricter, which is the direction the owner's asymmetry points. State it as union in the driver, not as an unspecified "baseline kept" | **hard gate** |
| 3 | E-capture rate does not rise beyond the declared tolerance | required |
| 4 | Fragmentation and merge rates are reported and do not worsen beyond the declared tolerance | required |
| 5 | E2E-6 (coding-session regression) passes | required |
| 6 | E2E-2 (same fact, different shape) shows no divergence for the **scored** arms; the transcript arm is inspection-only and reported as such | required (scored part) |
| 7 | **Attribution is separable from capacity** — at least one content arm shows an effect distinguishable from the single-variable cap control | required for a *useful* result; if it fails, the epic reports **"capacity dominates"** as the finding |
| 8 | Every number reproducible from a committed command + output | required |
| 9 | Results reported under **both** render modes (§7.4) | required |

**A run that satisfies (1) but violates (2) is a FAIL. A run that satisfies (2) but not (1) is a null
result, not a win.**

### 7.4 The code facts and dependencies that bound the arms

**⚠️ (i) `_stage_cap` is SHARED.** It reads `TORTOISE_EXTRACTOR_MAX_TOKENS` and returns it **ignoring the
stage default**, for **both** `_stage_cap(_S1_MAX_TOKENS)` (1500) and `_stage_cap(_S2_S4_MAX_TOKENS)`
(16000). **Raising the S1 cap to 4000 would ALSO set S2/S4 to 4000 — cutting them from 16000.** So the
capacity arm must vary `_S1_MAX_TOKENS` **alone**, by an in-process patch of the module global (which
`_stage_cap`'s argument re-reads per call), **never** the env var.

**⚠️ (ii) The compact render gates pack granularity on a FIXED trigger list.** The compact renderer filters
`memory_granularity` with `_PACK_TRIGGERS.get("dev:") + _PACK_TRIGGERS.get("product-strategy:")` applied to
**every** namespace's key — so under `compact`, `venture`/`agent-ops`/`pm` prose edits are gated on
dev/product-strategy word lists, and a business story matching neither receives **no granularity block at
all** at S2/S4. **⇒ Arm (b) measured only under compact would read the renderer, not the content.** This is
why item 8 and criterion 9 exist.

**⚠️ (iii) The capacity hypothesis is live and may bind before content does.** 30–65 A items with reasoning
inside ≤1,500 S1 output tokens is ~23 tokens/item. Both content arms increase output demand against that
same bound, so criterion 2 can fail **mechanically as the prompt improves**. That is why arm (c) is a
required control and why criterion 7 exists.

**⚠️ (iv) `extraction.sourceTypes` is a DECLARATION, not a live predicate — and this corrects an earlier
version of this document.** `pack_registry.py:1771` (that module's own §3.4) says it arms a pack when `active AND (sourceTypes
empty or contains source_type)`, so an **empty list means ALL sources** and a list excludes the rest. The
declared values on current `main`:

| pack | `extraction.sourceTypes` | would arm on a document? |
|---|---|---|
| `agent-ops` | `[conversation]` | no |
| `dev`, `product-strategy` | `[conversation, document]` | yes |
| `marketing`, `project-management` | absent → `[]` | yes (all sources) |
| `investment-portfolio-manager`, `venture` | `[]` | yes (all sources) |

**⛔ But `is_active_for()` has ZERO production callers** — `git grep` finds it only in `pack_registry.py`'s
own definition and in tests — so **every pack loads regardless of its declared list, and a `memory_granularity`
edit on any of them fires today.** `#11628` (open) records exactly this. The architecture doc's own scope note
agrees: *"this passage governs the DOCUMENT/TRANSCRIPT path only … the pack-level `extraction.sourceTypes`
activation predicate … has no production caller (`#11628`); do not read this as arming it."*

**⇒ The consequence is a DEPENDENCY, not a current trap.** The day `#11628` arms the predicate, `agent-ops`
(`[conversation]`) stops loading for a document — and any 5a edit written into it would silently stop firing,
while `dev`/`product-strategy` keep working. **Plan must note that dependency**; the epic does not pre-emptively
avoid `agent-ops` on a predicate that does not run. *(An earlier version of this section claimed the trap was
live. It was inferred from a declaration without checking whether anything consumes it — the same
measurement-vs-state failure the fleet rules warn about, caught in review.)*

### 7.5 Circularity — what actually breaks it

**A second annotator alone does NOT break it.** The arms were *designed from the ladder's content* (the
missing class was diagnosed from those rows), so agreement on the same rows measures labelling consistency,
not independence. Two further holes were found in review: **grading** (matching extracted items to gold
rows — where an arm-favouring bias would actually enter) had no named grader, and the held-out source was
not gating.

**What this epic commits to instead:**

1. **Pre-register** the arms, the MDE and the tolerances **before** the held-out source is opened.
2. **Grade blind**: the held-out source is annotated by someone who did not design the arms, and the
   grader is **not** the arm designer; the grading rule is written down before scoring.
3. **State the held-out result as GATING** — criterion 1's row now carries it explicitly, not as a footnote.

If only one of these is achievable, the epic reports the result as **"not independent"** rather than
claiming it is clean.

### 7.6 What the eval does NOT prove

It does not prove the loss is closed — only that it is reduced, on this source set, with this pack set. **And it does not attribute a lost item to the stage that lost it.** `ANTI_ROUTINE_EXCLUSION`
(`extractor_v2.py:433`, rendered into **both** S2 and S4 via `_s2s4_rules()` at `:602`) can delete at the
mapping stage an A item S1 **did** rescue — and a granularity change does not touch it. **⇒ Without per-stage
attribution, a null result cannot distinguish "S1 content is not enough" from "S2/S4 deleted what S1 kept".**
The driver must record, per lost A item, whether the S1 narrative still contained it. This was a P1 in Align
and a Research instruction; the earlier Scope draft dropped it.

The
research is explicit that the durable fix is likely the write-time gate, and a recorded owner correction
says *"how much we remember is a storage question, not an extraction question."* **This epic measures the
extraction half.**

**⚠️ Nor does it carry a spend figure — the run volume is stated here so Plan cannot discover it late.**
Arms: baseline + (a) + (b₁) + (b) + (a+b) + (c) = **6 configurations** (§1 item 3), each under **both**
renders (§1 item 8), over **≥3 repeats** per arm per source, on a source set of **15** (ten inputs +
three ladder sources + the over-cap document + the under-cap control) ⇒ **≈540 full S1+S2+S4 extraction
runs**, plus one held-out blind annotation. ⚠️ An earlier draft said ≈390 — it was computed from 5 arms and
13 sources, i.e. before arm (b₁) and the two length-control sources were added. **Plan must bound this** (drop the render duplicate on the control arm, or repeat only the
arms that clear criterion 2 on repeat 1) before the first run.

## 8. Dependencies and non-duplication

| relation | item | why it matters |
|---|---|---|
| **Reuse (unify)** | `tools/ax_write_eval.py` + `eval/how-to-use-tortoise/step1/inputs.json` (frozen 2026-10-22, ten business inputs) | already scores a written graph against a frozen gold and emits lost-evidence (`KIND-MISSING`); `--graph` re-scores committed artefacts |
| **Reuse (contract)** | `tools/kind_eval.py` gold schema; `battery/` | the gold contract and the harness core already exist |
| **Reuse (discipline only)** | `tools/longmem_eval/sweep_granularity.py` | its sweep is `chunk_turns` (the deferred `#14927` axis) and `_select_winner` returns `None` deterministically — **copy the pre-registered-grid discipline, not the sweep** (§7.1) |
| **Extend, don't copy** | `tools/experiments/extractor-v2/run_s1_granular.py` (`S1_TMPL`), `run_ab.py` (**`S1_RAW`** — a *different symbol*, so grepping `S1_TMPL` misses it) | both carry a **copy** of the S1 prompt, and **neither contains the `OPERATIONAL KNOWLEDGE` block** — no test asserts they agree. An arm measured from them would never see the de-bias. **Name one live prompt source; freeze the copies with an assertion.** |
| **Must not change** | `extractor_v2.py`'s `"counts, paths"` / `"ids, hashes"` lines | they are the declared provenance anchor for `value_gate.DECLARED_CLASS`, asserted by `tests/test_value_gate_4899.py`. The de-bias edit must not touch them. |
| **Must not duplicate** | `#14927` chunk/context ladder | sequenced **after**; here only as a turn-split question if capacity binds |
| **Must not duplicate** | `#4899` salience gate · `S2.2b` VET/DISCARD · `S6a` EMBED-DECISION | the write-time gates; the research says the durable fix lives here → **follow-on epic** |
| **Must not duplicate** | `#11002` re-narrate emphasis | measured; its one-document verdict kept the first narrative |
| **Decision home (do not fork)** | `#11081` + `OVERRIDES:` comment `6755286041` | the source-keying prohibition and any reopen live **there** |
| **Depends on** | **`#14431`** (open — *"a batch-ingested document is never extracted"*; provenance `#14415` review round 5, P3) | only if the substrate decision changed to "wire a document route". ⚠️ `#14415` itself is **MERGED**, so it is provenance, not the tracker |
| **Declared, not armed** | `#11628` — `is_active_for` has no production caller, so **every pack loads today** | `agent-ops` *declares* `sourceTypes: [conversation]`, so E2E-1 uses `venture`/`pm` for future-proofing — **but 5a may land on `agent-ops` today** (it fires), and would stop firing only once `#11628` arms the predicate (§7.4 (iv)). **That is a dependency, not a reason to avoid the pack** |
| **Relay posted** | `#14936` | three owner statements and the axis decision were relayed onto the issue on **2026-12-01** (comment `7328560624`) and **2026-12-02** (`7334491349`), with the 2026-12-07 relay `7484407697` and its correction `7484525921` — so they are **recorded**, not merely relayed |
| **Input, not design** | `docs/evidence/14936/granularity-ladder.md` | 150 rows; **C = 42 (28.0 %)**; the owner has not ruled on the C families |

## 9. Decisions — settled against the record

**Epic scope is settled. No decision here is outstanding.** Each item below was put to the recorded
record (the 2026-11-10 ruling, the owner's relayed statements of 2026-11-25, and the code) rather than
left as an open question — because a convergent answer that contradicts a recorded decision is not a
candidate for adoption at all, and an answer the record already supplies is not a decision point.

| # | decision | **settled as** | the record that settles it |
|---|---|---|---|
| **D1** | the axis | **PER-PACK (domain) policy + a source-independent core.** Per-source prompt text stays out. | the 2026-11-10 ruling forbids prompt text keyed on source type, so per-pack is the only mechanism that needs no reopen; the owner's own words point the same way |
| **D2** | is the pack content inside the ruling? | **Half of it is, and the split is by CONTENT not by declaration site: the **durable/ephemeral rule** is permitted (the ruling names it as protected); an **approval/hand-off step list** and a **role→responsibility partition** are NOT** — the ruling's forbidden example is *"a call's action items"*, *"whichever pack declares it, and however the pack names its domain"*. | the ruling's carve-out paragraph, quoted in full at §2.1 point 2. ⚠️ **An earlier version of this doc claimed the whole edit was permitted** — it quoted only the protective half. **The step-list half is a reopen of `#11081`, not a decision this epic may take.** |
| **D3** | the content | **5a (in): restate the durable/ephemeral rule** so `approval · assignment · meeting` are durable rather than *"logistics"*, then prune by the eval. **5b (out→reopen `#11081`): the step list and role partition.** | the owner's principle — *"filter out the bad and keep the good reliably"* — plus criterion 2, which forbids dropping an A item the baseline kept |
| **D4** | the metric | **`C_FN >> C_FP`; lost-evidence as the headline; criterion 2 a HARD FAIL on any repeat; MDE pre-declared before the first run.** | the owner's relayed statement: over-filtering is the worse failure, memory being maxed is the slower one to anger a customer |
| **D5** | independence | **Pre-register, grade blind, report the held-out result as GATING.** | pre-registration is writing the MDE down before the run (free); blind grading is a fresh-context reviewer, which the review protocol already mandates — no extra spend, so not a spend gate |
| **D6** | the substrate | **Direct `extract_session_v2(..., sdk=None)` now.** | verified on current `main`: `batch_ingest.py:49` still records that wiring extraction *"DOES need a second change"*, so no production document route extracts today — `#14415` merged its API surface, not that change, and **`#14431`** (open) is the tracker for it |
| **D7** | the per-shape channel (A1) | **Deferred to a follow-on.** Off by default, reversible, and needs its own design. | ruling constraint 1 permits shape-keyed labels, so nothing is foreclosed — only sequenced |

**If any of the seven is wrong, say so and that decision re-opens in its own home** (D1/D2/D7 → `#11081`;
the rest → here). That is a reopen, not a caveat: it is argued with evidence, never adopted over.

## 10. Open items carried into Plan

1. **The MDE and the tolerances** (criteria 1, 3, 4) — set **before** the first run.
2. The exact pack edit list and wording (§9 **D3**).
3. ~~Whether the ten frozen inputs suffice as the primary set~~ — **settled in 7.1**: they are a *format
   reference*, and the source set is extended with the over-cap document, the under-cap control and the A9
   non-decision-dense source. What remains for Plan is **A9's annotation**, not the question.
4. The grader's identity and the blind-annotation protocol (§7.5).
5. **The run-volume bound** (§7.6): ≈540 extraction runs as specified. Bound it before the first run.
6. **The reopen of `#11081` for item 5b** — the step list and the role→responsibility partition, with the
   ladder as evidence. **Owed and not yet filed** (verified 2026-12-07; see §1's 5b item), and **not** adopted
   inside this epic.
7. **The `#11628` dependency** — `extraction.sourceTypes` is a declaration with no production caller today,
   so a 5a edit fires on documents now; the day `#11628` arms the predicate, an `agent-ops` edit stops firing
   (§7.4 (iv)). Note it in Plan, do not pre-empt it.
8. **`agent-ops` declares `conversation` only** (§7.4 (iv)) — a *declaration* with no production consumer
   today, so it loads now and a 5a edit there fires. ⚠️ **If `#11628` arms the predicate first, that edit
   stops firing** — bound the arm accordingly, and file the arming change separately (it would change which
   packs load for every source and confound every arm here).

---

## 11. Review cycle log

**Scope reviewer: 13 findings.** Fixed: MDE + document-level unit of analysis added (§7.3); the §7.2/§7.3
contradiction resolved by naming criterion 2 the sole governor and repricing MERGED (§7.2); criterion 2
made exact ("any repeat"); arm (c) made single-variable via an in-process `_S1_MAX_TOKENS` patch, and the
inert "chunk" lever dropped (§7.4); the route narrowed to the direct substrate with the `m2` env pin and
the #1727 replay guard named (§7.1); a coding-session source **with its own gold** added (§7.1, E2E-6); the
circularity claim replaced with pre-registration + blind grading (§7.5); axis point 1 **narrowed** (§2.1
point 3); the A1 surface **restored** as surface 7; Ontology lowered and Architecture raised (§4); the value
map's two internal rows reframed and item 7 handled (§3); an arm-scoped E2E case added (E2E-5) and E2E-6
moved to a unit test; "primary source set" defined (§7.1) and the added business source moved **into** the
gold.

**Duplication/architecture reviewer: 6 findings.**

| verdict | finding | disposition |
|---|---|---|
| **unify** | the per-pack durable/ephemeral mechanism **already ships** (`memory_granularity` → `_granularity_text` → S1, and the structured `valueGate`/`promptFragments` twin) | §1 item 5 and §2.2 now say **"writes prose into a declaration that already ships"**, not "implements" |
| **unify** | `S1_TMPL` is **copied** in two experiment runners that lack the `OPERATIONAL KNOWLEDGE` block | §8 row "Extend, don't copy" — name one live prompt source, freeze the copies with an assertion |
| **unify-contract-keep-drivers** | **four** extraction/gold instruments already exist (`ax_write_eval`, `kind_eval`, `longmem_eval`, `battery`) | §1 item 1 + §7.1 + §8 now **reuse** them; a fifth gold format is forbidden |
| **keep separate** | the shape-label channel vs `kind` / `KindClassifier` | §2.2 keeps it separate **with the constraint** that how `shape:rule` relates to `agent-ops:rule` must be declared |
| **architecture 1** | compact render gates pack granularity on a **fixed** dev/product-strategy trigger list for every namespace | §1 item 8, §7.1 render row, §7.4 (ii), criterion 9 |
| **architecture 2** | the arms are **not separable**: the S1 cap binds before content, and `_stage_cap` is shared | §7.4 (i)+(iii), arm (c) redesign, criterion 7 |

**Two findings named but not expanded by the reviewer, carried here:** (AS1) `agent-ops` declares
`sourceTypes: [conversation]`, so a *document* contradicts its own declaration once `#11628` arms → E2E-1
uses `venture`/`pm`; (AS2) `S1_TMPL`'s `"counts, paths"` / `"ids, hashes"` lines are the provenance anchor
for `value_gate.DECLARED_CLASS` → the de-bias edit must not touch them (§8).

---

### Cycle 2 — convergence re-review (fresh context), 15 findings, all dispositioned

The cycle-1 log above called criterion 2 "the sole governor". **That was wrong and is retracted**: the
section named two different deciders, so §7.2 now states **two gates** (criterion 1 effect, criterion 2
no-regression) and the cost score reports only.

**The two that mattered:**

1. **P0 — the permission was overstated.** Cycle 1 quoted only the *protective* half of the 2026-11-10
   carve-out. The ruling's own next paragraph says the carve-out **"is about CONTENT, not the declaration
   site … 'declared for a *domain*' distinguishes nothing"**, and names *"a call's action items"* as
   forbidden *"whichever pack declares it, and however the pack names its domain"*. **⇒ Item 5 split:
   5a (durable/ephemeral rule — the ruling's protected example) is IN; 5b (step list + role→responsibility
   partition) is OUT and is a reopen of `#11081`.** §2.1 point 2 now quotes the paragraph in full.
2. **P1 — the primary source set sat on the wrong side of `_SOURCE_TRANSCRIPT_CAP`.** The ten frozen inputs
   are **143–440 chars**, all *under* the 8000-char cap, so each always ships its raw transcript to S2/S4 and
   **the defect cannot manifest**; the three ladder sources are 55k/492k/85k and always do. Nothing sat
   between the regimes, so the 9/50 figure was never sampled as the target. ⚠️ **Direction corrected in
   review:** the 9/50 are the documents that **carry** a transcription block, and the block is emitted only
   when `len(text) <= _SOURCE_TRANSCRIPT_CAP` — so 9/50 are **under-cap (block-carrying)** and ~41/50 are
   **over-cap (no block)**. An earlier revision called the 9/50 "over-cap", inverting the finding the epic
   rests on. §7.1 now states a length
   requirement with an under-cap control, and demotes the ten-input gold from "A-class gold" to a **format
   reference** (it is a layer/kind classification gold).

**The rest:** `ANTI_ROUTINE_EXCLUSION` restored as a named confounder with per-stage attribution (§7.6 —
a null result was otherwise unattributable); `ax_write_eval` **cannot consume** the chosen substrate (it
scores a written graph, `sdk=None` writes none) so the driver scores `payload` and borrows only its matching
logic; `sweep_granularity` sweeps `chunk_turns` (the deferred `#14927` axis) so it lends discipline, not a
sweep; five E2E cases' fixtures are now named; criterion 2's reference set defined as the **union** of what
baseline kept; the two-headline and two-governor contradictions resolved; `§12` → `§10` dangling pointer
fixed; E2E-7 restated as relative and its count corrected to **6 E2E + 1 unit test**; E2E-4's section cites
corrected to the ladder's `P2a/P2b`; `run_ab.py`'s symbol is **`S1_RAW`**, not `S1_TMPL`; the ~**390-run**
volume that had no cost figure is now stated with a bound owed to Plan; the word-swap discriminator restored
as arm **(b₁)**; and the cycle-1 surface 4 (asking the owner to re-confirm an already-recorded decision) is
gone.

**One self-correction, recorded rather than quietly deleted:** §7.4 (iv) originally claimed an `agent-ops`
edit would *never fire* on a document. **The declaration is real but nothing consumes it** —
`is_active_for()` has **zero production callers** (`#11628`, open) — so every pack loads and the edit fires
today. The claim was inferred from a declaration without checking its consumers; it is now stated as a
**dependency**, not a trap.

---

### Cycle 3 — second convergence re-review (fresh context), 9 findings + 1 VGATE failure, all fixed

**The P0 was mine, and it was a retraction that did not propagate.** Cycle 2 corrected 7.4 (iv) — that
`extraction.sourceTypes` has **zero production callers** (`#11628`), so every pack loads and a 5a edit fires
today — but the *retracted* claim survived verbatim in section 8's dependency row and section 10 item 8,
where it still read *"agent-ops … never loads for a business document"* and *"arm (b) must not land on
agent-ops"*. **A correction applied in one section and not its echoes is worse than no correction**, because
the document then argues both ways and Plan reads whichever it finds first. Both now carry the
**dependency** form.

**The rest, in one pass:** 7.2 *still* said "one governor" in its heading, "for the report's headline" on the
cost score, and "That is now the single governor" — the exact contradiction cycle 2 claimed to resolve;
7.6's ~390-run volume was computed from an arm set and source set that no longer existed (5 arms x 13
sources, before (b1) and the two length-control sources) and is now **6 x 2 x 3 x 15 = about 540**; the
measured **9/50 was labelled "over-cap" when it is the UNDER-cap, block-carrying population** — the block is
emitted only when the text length is at or under `_SOURCE_TRANSCRIPT_CAP`, so the direction was inverted on
the finding the epic rests on; the **5a/5b split was not propagated**, leaving 2.1's measured defect, the
customer-value row and E2E-1 all asserting the deferred 5b content — all three restated at the rule level;
*"the raw fallback is filter-proof"* overstated the cap (`ANTI_ROUTINE_EXCLUSION` still filters at S2/S4);
`9 surface 7` pointed at a section that has D-decisions, not surfaces; criterion 1's row did not actually
carry the held-out gate 7.5 promised; section 10 item 3 re-opened a question 7.1 had settled; the fixture row
said "five cases, one each" then listed four; and 7.4's heading said "two code facts" over four items.

**VGATE also failed** on an unattributed section reference in 7.4 (iv) pointing at pack_registry.py's *own*
section 3.4, which read as a dangling internal cross-reference. Attributed.

### Cycle 4 — post-hoc review at the PR's final head (fresh context), 5 findings, all fixed

**Cycle 3's own P0 was this cycle's theme: a correction that did not propagate.** Three of the five findings
are the *echo* of a correction the log above already recorded, still standing in the section the log did not
touch.

| # | finding | fix |
|---|---|---|
| 1 | P2 — §10 item 5 still carried **~390** extraction runs while §7.6 says ≈540 and explicitly retracts ≈390 (cycle 3's fix reached §7.6 and not its §10 echo) | §10 item 5 → **≈540**, matching §7.6 |
| 2 | P2 — the Out of Scope list still pointed at *"(§9 surface 7)"*, a section that holds **D1–D7**, not surfaces — the same dangling reference cycle 3 recorded as fixed (it was fixed at §2.1's reference, not this one) | → **§9 D7**, the per-shape channel's own decision row |
| 3 | P2 — the header said *"A cycle-3 convergence review is owed before Plan"* while §11 logs cycle 3 completed, with 9 findings + 1 VGATE failure, all fixed | the header no longer claims a cycle is owed and states the cycles and counts it logs (cycle 5 then made that count-free — a restated total re-stales) |
| 4 | P2 — *"Inputs: Align (`NO ISSUES FOUND`)"* — the Align doc's Appendix logs **five** cycles, every one returning findings (the last a P3) and records no clean verdict | inputs now describe what Align actually logs (a cycle per round, all findings fixed — no total restated) |
| 5 | P2 — §2.3 said *"the packs sit at 8–16 %"*, a span between the two **pack** offsets, which are glob-order dependent (`tortoise/value_extractor.py:341`) and therefore not reproducible by a reader | → *"the pack block sits in the first third"*, with the invariant 75.1 % / 83.2 % and the 8-point margin kept unchanged; the S1 evidence file carries the measurement |

**No directional claim in this document changes.** Where cycle 3's log and this one disagree about what was
fixed, this one is right: the section it names was read at the head this cycle reviewed (`9f15e84a74`).

### Cycle 5 — second post-hoc review at the PR's head (fresh context), 3 findings, all fixed

**The lens this cycle was asked for was "does a present-tense claim still hold at this head" — and every
finding is that class, including two the cycle-4 edits themselves created.** That is the honest result: the
fix commit moved the head, so two counts it wrote (Align's cycles, this document's cycles) were stale
against the very files it changed.

| # | finding | fix |
|---|---|---|
| 1 | P2 — the header said **"five review cycles"** for Align (*"the last a P3"*), which cycle 4's own edit invalidated: the Align Appendix now logs **six**, and the sixth's finding is a P2 | the count is **removed**, not incremented — *"a review cycle per round … see it for the count rather than here"* — because a self-referential count re-stales on the next append (Align's cycle 5 reached the same conclusion from the same experience) |
| 2 | P2 — the header said **"three cycles"** while §11 logged **four** (cycle 4 is this document's own post-hoc log) | the sentence now enumerates the cycles and their counts instead of stating a total |
| 3 | P2 — **§2.2's heading read "What is implemented on each axis"** with status cells *"edited here"* / *"5a edited here"*, in a document that implements nothing — the exact assertion §11 records as corrected in §1 item 5 and which never reached §2.2 | heading → **"What each axis would change"**, a leading sentence stating nothing is implemented, and the cells → *"Plan edits here"* / *"5a in scope; 5b deferred to a reopen"* |

**No decision changes.** D1–D7, the 5a/5b split, the ≈540-run bound and the eval design are untouched; the
corrections are about what this document claims to have *done*, which is nothing.

### Cycle 6 — third post-hoc review at the PR's head (fresh context), 3 findings, all fixed

| # | finding | fix |
|---|---|---|
| 1 | **P1 — this document twice said the 5b reopen was *"Filed as a reopen of `#11081`"*, and no such record exists.** Verified 2026-12-07: `#11081` carries 266 comments and **none** mentions `14936` or a step list; no separate issue covers it either | both sites now say the reopen is **OWED and NOT YET FILED**, with the verification date and what was checked — a citation to a record that does not exist is worse than naming the gap, because the next lane stops looking |
| 2 | P2 — the decision table's **"Relay owed"** row still said the three owner statements and the axis decision were *"relayed, not recorded"*, which the 2026-12-01/02/07 relays on `#14936` made false | row is now **"Relay posted"**, naming the comment ids and dates, so a lane can follow them instead of re-relaying |
| 3 | P2 — the `WORKTREE-REPORT.md` count in the ladder (and the matching claim in Align's log) went stale when another run was appended to the report | **the count is removed** at both sites: the report is the record, and a restated total re-stales on the next append. This is the third appearance of that exact class in this document set, which is why the remedy is deletion rather than an updated number |

**No decision changes.** D1–D7, the 5a/5b split, the ≈540-run bound and the eval design are untouched. What
changes is that the document no longer cites a reopen that was never filed.
