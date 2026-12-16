---
title: "Epic align — operating-model extraction, with an eval proving it (#14936)"
type: planning
domain: capability
doc_status: draft
created: 2026-12-01
updated: 2026-12-01
ownedBy: epistemic-team
subjects.team: organisation-design-team
aboutObjects: "#14936, extractor granularity contract, ontology packs"
aboutSubjects: tortoise-extractor
governingAgreement: "#14936"
---

# Epic strategy alignment — #14936

**Epic:** *Operating-model extraction, with an eval proving it.*
**Stage:** 1 of 6 (Align). **Gate:** verifier. **Review cycles:** see the Appendix cycle log.
**Decision: PROCEED.** The epic's problem is validated. **The mechanism the lane brief proposed is
refuted** (§3.1), so Research begins with two live candidates rather than one — and the axis choice is
an owner decision at the Scope gate (§11).

> ⛔ **Read §3 before §4.** A recorded owner decision refutes the brief's *mechanism*. The epic's
> **problem** survives and is **stronger** than the brief claimed; its **proposed solution** does not.
>
> ⚠️ **Locator discipline.** `tortoise/extractor_v2.py` is ~20k lines at this head and its numbers drift
> between revisions. **Symbol names are authoritative; line numbers are convenience.** The
> `EXTRACTOR-V4-ARCHITECTURE.md` subsection cited in §3 carries its **own** revision pin
> (`25b84d6599`) — cite its *section title* and `OVERRIDES:` marker, never the arithmetic.
>
> ⚠️ **Quote discipline.** Three owner statements in this document come from **this lane's dispatch**,
> not from any repo artifact or issue (**verified 2026-12-01**: `#14936` had **zero comments**). They are marked
> *(relayed)* wherever quoted and are carried onto the issue per §3.3. A quote with no recorded home is
> not evidence; it is a report.
>
> ⚠️ **Stale as of 2026-12-07, and the relay it asked for has been posted.** `#14936` now carries **four**
> comments: two are headed DECISION RELAY (`7334491349`, `7484407697`), one is the correction to the second
> (`7484525921`), and the 2026-12-01 status comment carries the first relay (`7328560624`). Read the "zero comments"
> finding above as the **2026-12-01 state it was measured in**, not as the issue's present state — the
> per-pack axis has since been relayed onto the issue and is no longer "relayed, not recorded".

---

## 1. What the epic is

The first extraction stage (S1 `NARRATE`) restates a source as connected prose, and **that prose is the
only text the typed mapping stages S2.1/S2.4 read** for the documents this epic is about (§2.1 row 3).
S1 carries a **global, hard-coded** instruction to discard process detail. On an agent session that
separates noise from signal. On a business document the process *is* the operating model, so the same
instruction deletes the product's value.

*(relayed)* — *"we don't need to summarise everything, we want the business logic / operating model."*
(`#14936`'s body carries the same intent as *"the business logic / operating model"*; the fuller sentence
is dispatch-only.)

The epic delivers (a) a corrected S1 contract, and (b) an eval that proves the right granularity with an
**asymmetric** loss function.

---

## 2. Ground truth — verified in code, and where the brief is wrong

Every locator was re-derived by reading the tree at `c83f59b67d` and independently re-checked across
every review cycle logged in the Appendix. The brief's three factual claims were re-derived rather than trusted; **all three
are wrong in ways that change the design — two in the epic's favour.**

### 2.1 Where the filter actually lives

| # | brief's claim | verified reality |
|---|---|---|
| 1 | "The first-stage granularity contract is written for coding sessions" | **Right in substance, wrong about WHERE.** The passage is **not** a constant and **not** owned by `_granularity_text()`. It is a hard-coded paragraph inside the `S1_TMPL` literal: *"De-emphasize process — no commit hashes, no test counts, no PR numbers, no review findings, no tool calls, no build steps — unless they DIRECTLY change state or reveal durable belief."* **`_granularity_text()` injects only pack prose, `STATE_VALUE_CARVE_OUT`, `SHORT_SESSION_FACT_RULE` and `_pack_hints_text`.** Editing that function would not touch the defect. |
| 2 | (implied) one contract to change | **Wrong — three stage-level contracts, and the brief names the wrong second one.** The **class-level** filter is `ANTI_ROUTINE_EXCLUSION` (*"routine operational asides… must NOT be emitted… TRUE IS NOT ENOUGH"*), which reaches **both** mapping stages through `_s2s4_rules()` → the `{anti_routine}` slot, and is **restated by reference** in `S4_TMPL` (*"Do NOT pad with process chatter… same STRICT EXCLUSION as S2"*). ⚠️ Its own header records that **S1 deliberately does not get it** — so it is an S2/S4 filter, not an S1 one. The token-level list in `S2_TMPL` (*"Mechanics TOKENS drop: file paths… build steps"*) is **different and narrower**, and **already carries a strip-don't-drop clause** (*"a decision that references an issue/PR is still a DECISION"*). **A fix at S1 alone leaves S2/S4's anti-routine filter intact.** |
| 3 | "Nothing downstream can recover it" | **Understated — the strongest finding in the align.** (a) `_render_source_transcript` returns `""` above `_SOURCE_TRANSCRIPT_CAP = 8000` chars; a document arrives as **one turn** with a measured **median ~5,211 tokens**, and **only 9 of 50 measured documents carry a SOURCE TRANSCRIPT block at all**. **For the median business document there is no raw fallback inside S2/S4: S1's narrative is the only carrier, so the loss is total, not degraded.** (b) `quote` resolves its turn anchor against raw EDUs, so *quotes* survive — but quotes are not the operating model. |

### 2.2 The capacity bound the brief did not mention

`_S1_MAX_TOKENS = 1500`, applied by `_stage_cap`. **Measured on the cold arm: 34 of 50 documents (68 %)
take two S1 calls** because the narrative hits the cap (`14343-amplify/README.md`; the **warm** arm is 64 %,
32 of 50, re-counted from `14277-extractor-cost/measurements.jsonl` because the bundle publishes no warm
figure). **A ~5,200-token document compressed into ≤1,500 narrative tokens is a capacity bound that no
instruction change relaxes.** A **further** competitor sits in S1 itself: its **layer ordering** (*"EVENTS
(secondary): only as context for why state changed"*) demotes process/events before the process paragraph
is ever read. Plus `ANTI_ROUTINE_EXCLUSION` **at S2/S4** (§2.1 row 2). **The "instructional, not
capacity-driven" argument is true of `chunk_size` (`#14927`) and false of this cap.**

### 2.3 What the route evidence actually shows — and the blocker it exposes

⚠️ **Cycle 3 found this section's predecessor wrong, and the correction is material.** I had claimed
documents reach `extract_session_v2` on a **batch/indexer** path. **They do not, at this head.** The
production drain passes `runner = _batch_item_runner(...)` into `BatchCoordinator.run_item`, and that
runner calls `sdk._index_process_unit(..., llm_model=None)`, which **reads, embeds and files** — it never
reaches `extract_session_v2`. The module says so outright in `tortoise/batch_ingest.py`: the production
per-file indexer *"spends no model tokens — it embeds and files … wiring extraction DOES need a second
change"* (`#14415` review round 5, P3).

**What IS evidenced:** documents **can and did** traverse the real pipeline in a **measurement arm** —
`docs/evidence/14277-extractor-cost/measurements.jsonl` holds **100 doc rows (50 cold + 50 warm)**, every
one `turns: 1`, with per-document `s1.calls`; and per-median-document call counts (**3.98 — s1 1.68,
s2 1.16, s4 1.14**) are recorded in `docs/evidence/14343-amplify/decomposition.md`. `batch_ingest.py`'s
`TOKENS_PER_MEDIAN_DOCUMENT` is a **spend** constant, not a call count.

**⇒ This splits A2 into two claims, and only the first is supported:**

- **A2a — documents are *extractable* through `extract_session_v2`** — **HIGH**, evidenced by the measurement arm.
- **A2b — a *production* document route reaches extraction** — **FALSE at this head.** It is unwired, and
  wiring it is a prerequisite for the eval, not a footnote (§11 surface 6).

**Consequence for the epic:** an eval that grades document extraction needs a route to run on. Today that
is either the capture path (a document as one turn) or work that has not been done. **This does not
invalidate the epic — it adds a prerequisite to it, and it is the kind of prerequisite that is cheap to
state now and expensive to discover mid-build.**

`compile_stories` drops a sentence at token overlap `>= 0.85` keeping the earliest, and is **upstream** of
typed extraction (`story = compile_stories(...)` → `run_s2(model, story, …)`). Chunking is default **50**,
band **40-60**, as parameter defaults only — **there is no `CHUNK_SIZE` symbol on the production path**
(the one in the tree is the eval harness's own: `tests/eval/write_path/raw_vs_narrative.py:57`).

### 2.4 What reframes the epic — and what undercuts my own recommendation

**All seven shipped packs declare `ontology.memory_granularity`** (verified by parsing each manifest):
`product-strategy`, `marketing`, `agent-ops`, `dev`, `venture`, `investment-portfolio-manager`,
`project-management`. The per-pack seam exists and is populated.

**But the brief's inferred conclusion — "the packs already say the right thing" — is FALSE, and I
withdraw it.** The packs are not silent on the operating model; they are **inconsistent** about it, and the
inconsistency is specific. *(Cycle 1 overstated this as "no pack declares actors/process durable", which
was wrong; cycle 2 then used three different counts for it. One count, with names:)*

**Five of the seven packs declare a durable fragment of the operating model** — `dev`, `venture`,
`investment-portfolio-manager`, `product-strategy` and `agent-ops` — and the fragments are these:

```text
dev                     "the delivery flow shape (theme → epic → issue → PR → deployment)"
venture                 "who owns which action item and by when"
investment-portfolio    "when each position was last marked, by whom and as of which date"
product-strategy        "the productDelivery chain itself"
agent-ops               "the rule text, the situation that created it, and the reasoning"
```

**What the packs declare EPHEMERAL — the coordination steps, which are exactly the operating model:**

```text
product-strategy        Ephemeral: ticket status, sprint mechanics, meeting logistics.
project-management      Ephemeral: card/board status, sprint burndown, assignment logistics,
                        issue triage.
agent-ops               Ephemeral: rule mechanics, approval logistics, tool-specific workarounds.
venture                 Ephemeral: meeting logistics, attendance, scheduling, pleasantries, and
                        superseded restatements of a state already recorded.
```

**Four packs, not three — and `venture` appears in BOTH blocks.** It declares *"who owns which action item
and by when"* durable and *"meeting logistics"* ephemeral, so meeting logistics is ephemeral **by its own
manifest**, not only by `product-strategy`'s. ⚠️ An earlier revision of this block listed three packs, which
made `venture` look like it treated meetings as durable — the opposite of its manifest, and the opposite of
what the S1 evidence and the research brief both count.

And **no pack declares an approval/hand-off step list, and none declares a role → responsibility
partition** — the §5.0 form, which is falsifiable, rather than the unfalsifiable *"appear nowhere as a
set"* an earlier revision used. The delivery **flow** and **ownership** are durable; the coordination
**steps** are not. The shipped `packs/_template/manifest.yaml` **teaches the same register in a
commented-out example** (*"Ephemeral: mechanics, logistics, tool workarounds"*) — it is a **comment**, not
a declaration, but it is what the next pack author copies.

So the honest statement, replacing the cycle-1 absolute:

> **The packs declare a policy, and that policy is split: the delivery *flow* and *ownership* are
> durable, while the coordination *steps* — meetings, assignments, approvals — are ephemeral. Relocating
> the global filter into per-pack policy would let the mechanism succeed while the content still
> discards the operating model, because the displacement target names the flow and not the steps.**

**⇒ B′ is a targeted edit of named entries, not a rewrite** (§4), which makes it smaller and cheaper than
cycle 1 implied — and its rule half (5a) is no less necessary. ⛔ **B′ is two things, and Scope split them:** **5a** = the durable/ephemeral rule (in-scope) and **5b** = the step list + role→responsibility partition (**forbidden**; deferred to a reopen of `#11081`). **Only 5a survives into the epic**; the B′ reasoning below is retained as the argument for 5a and as the evidence a reopen would need.

**What the code genuinely does not do** is let pack policy *compose with or displace* the global literal.
There is **one partial exception**, and I must name it against my own recommendation: `run_s1` takes an
`emphasis` parameter that appends the pack's granularity at full strength into the same S1 slot, driven by
`_renarrate_emphasis` on `#11002`'s re-narrate arm. §4-G restates what that arm actually is; it is not the
cheap experiment cycle 1 claimed.

---

## 3. The contradiction test — run FIRST

**Is there a decision this would contradict? Yes — two, pulling in opposite directions.**

### 3.1 The architecture ruling (refutes the brief's *mechanism*)

`docs/architecture/EXTRACTOR-V4-ARCHITECTURE.md`, section **"⭐ What a source type may NOT vary — the
extraction PROMPT (owner decision, 2026-11-10)"**, carrying an `OVERRIDES:` marker whose home is `#11081`
comment `6755286041`:

> **OVERRIDES:** per-source / connector-keyed prompt sets — Onyx's federated path … is the measured
> comparable that does key a prompt on the source brand … this ruling forbids both routes, because the
> mapping carries the shape and the text and never the product identity, so one shared prompt is
> steered by labels instead of forked per source.

and, in the same subsection:

> **So, plainly: pack-scoped prompt text keyed on the source type counts as varying the prompt.** A
> source-type profile may emit **labels and units**; it may not emit prompt text.

**Consequences, applied without softening, and with the correction the review forced:**

1. **The brief's *prompt text* is forbidden.** Its "document-shaped granularity contract (per source
   profile)" is prompt text keyed on source type. Not adoptable, not adoptable-with-a-caveat, not a
   footnote. **The route is a reopen of `#11081`** — evidence in front of the owner, argued there. (The
   existing reopen on `#11081`, `6754938117`, contests only two *evidence cells* and explicitly says
   *"Not a challenge to D2"*; the prohibition stands regardless.)
2. ⚠️ **The ruling forbids the TEXT, not the SHAPE AXIS — I had over-collapsed the two.** The same
   reopen opens with *"Shape-keying beats a source-branded prompt set"*, and the subsection's constraint 1
   reads *"Key on the shape the reader found, not on the product… the shared prompt is steered by those
   labels."* **⇒ A shape-keyed profile emitting LABELS AND UNITS is permitted and remains live**
   (alternative A1). Only shape-keyed *prompt text* is out (A2).
3. **The carve-out is narrower than I first claimed — and the sentence that governs it is this one:** the
   subsection warns that *"the carve-out is about CONTENT, not the declaration site"*, because *"every pack
   hint in the schema is declared per pack, and a pack **is** a domain"*. That is the sentence that decides
   whether relocating content into a pack **launders** it. It cuts both ways: it protects *"text stating the
   **domain's** policy — `memory_granularity`'s durable/ephemeral rule, a `valueGate` keep/drop list"*, and
   it means **moving text into a pack does not by itself make it compliant**. B moves *domain* content
   (safe); B must **not** become a home for source-shaped instruction (which would launder it). That is
   why A4 is MEDIUM-HIGH and needs an owner ruling, not a lane's inference.

### 3.2 The epic's own recorded scope (which this align reverses on the axis question)

**`#14936`'s body records the opposite of the redirect**: *"The change is **per source class** — a
document-shaped variant selected by what the source is, not a replacement of the session one."* The brief
repeats it and adds a non-negotiable: the two axes, *"do not collapse them"*.

**⇒ The axis question is the owner's, and it is a Scope-gate surface (§11 surface 1).** Applying the
contradiction test to the architecture ruling while waving through the issue's own recorded scope would be
exactly the asymmetry the test exists to prevent.

### 3.3 The owner's statements — and DECISION RELAY

Three owner statements are load-bearing here and **none is recorded in the repo**: the "operating model"
framing (§1), the over-filtering loss statement (§7), and the axis question — *"we can organise per
document source but perhaps is more per-pack? (core+packs)"* — which is quoted **here** because this is
where the axis question is argued (§3.2 states the recorded scope it bears on). `#14936` had **zero
comments** when this was written (**verified 2026-12-01**; it now carries four, with the relay posted as
`7328560624` and carried by the two DECISION RELAY comments — see the ⚠️ note in the header). All three come
from **this lane's dispatch**.

**DECISION RELAY applies: they must be posted onto `#14936`** so the next lane reads them from the issue
rather than re-deriving them from a session. Until that comment exists, the per-pack axis is a *question*,
**not** an owner decision, and this document does not treat it as authorization.

---

## 4. Alternatives considered

| # | alternative | verdict | why |
|---|---|---|---|
| **A1** | **Shape-keyed profile emitting LABELS AND UNITS** (`actor · process step · hand-off · rule · decision · rationale`), steering the shared prompt by those labels | **LIVE — the permitted remnant of the brief** | The ruling forbids the text, not the axis, and its own constraint 1 endorses label-keying. **Not built**: nothing emits those labels or steers by them. Scope weighs it against B. |
| **A2** | **Shape-keyed profile emitting PROMPT TEXT** (the brief's literal proposal) | **REJECTED — contradiction test** | Forbidden by the 2026-11-10 ruling. Route is a reopen of `#11081`, not a build. |
| **B** | **Make the process filter domain policy a pack can override** — lift the `S1_TMPL` literal into a core **default** `memory_granularity` entry a pack's declaration displaces, and reconcile the `{anti_routine}` slot | **RECOMMENDED, together with B′'s rule half (5a) only** | Inside the least-contested reading of the carve-out; reuses two shipped seams; no per-source branch, registry or fork. ⚠️ **Alone it fails** — see §5.0. |
| **B′** | **Extend the packs' durable lists** with the coordination steps they currently mark ephemeral (approval/hand-off steps, role→responsibility) — **a targeted edit of named entries**, since the flow and ownership fragments already exist (§2.4). ⛔ **The half that survives is its RULE half (5a): restate each document-armed pack's `memory_granularity` so the durable/ephemeral rule admits `approval` · `assignment` · `meeting` instead of filing them as *logistics*.** The step list and the role→responsibility partition are 5b, and the verdict cell forbids them | ⛔ **SPLIT BY SCOPE — only its RULE half (5a) survives; not the step list (5b)** | Without it the packs declare the flow and still discard the steps. ⚠️ **Scope re-read the 2026-11-10 ruling: the approval/hand-off step list and the role→responsibility partition are FORBIDDEN prompt text (*"a call's action items"*, *"whichever pack declares it"*) and are deferred to a reopen of `#11081` (5b). Only the durable/ephemeral RULE edit (5a) is in scope.** ⚠️ **Not shipped until A4 is ruled (§11 surface 2)** — surface 2 gates **5a**, and the old surface 3 pointer is dead (§11's note). **B′ without B is alternative E**, which this table rejects. |
| **C** | **Fix `docs_miner.py` instead** | **DEMOTED to a route-coverage question** | `docs_miner` is a markdown-corpus miner (`extract_claims` is *"Pure: no graph, no IO, no model"*) and `ingest.py` is the legacy v1 CLI — **not** the business-document route. Documents are **filed** on a batch/indexer path that **embeds and files without extracting** (§2.3); the evidenced extraction route is the **measurement arm**, and a production one is the open prerequisite (A2b). The premise is therefore not void, but it is not yet wired either. Residual: *which customer route*. |
| **D** | **Stop filtering at S1; let the existing salience gates drop noise** (`S2.2b` VET/DISCARD, `S6a` EMBED-DECISION) | **REJECTED as primary, kept as fallback** | The architecture already separates *keep the row* from *keep the vector*, so the instinct is sound — but a noisier narrative degrades the very mapping it feeds, and it is a much larger change. |
| **E** | **Rely on `extraction.valueGate` / `promptFragments` addition alone** (keep-lists, S1 untouched) | **REJECTED as insufficient** | Addition cannot cancel a hard-coded global prohibition. That is the current failing state. |
| **F** | **Tune chunk size / context window (`#14927`)** | **REJECTED — sequencing** | The filter is instructional; tuning size first measures the defect. ⚠️ **This argument does NOT cover `_S1_MAX_TOKENS = 1500`** (§2.2), which is a capacity bound and must be measured separately. |
| **G** | **Arm `#11002`'s re-narrate `emphasis` on the first pass** | **NOT the cheap experiment cycle 1 claimed — see below** | The seam exists, but reusing it is neither free nor decision-free. |

### 4.1 What G actually is (cycle 2 correction — my cycle-1 characterisation was wrong on four counts)

1. **It is not "decision-free".** `_renarrate_emphasis(reason)` has exactly **one** caller — the retry
   block after a failed extraction — and its emitted text asserts a premise about a *previous attempt*
   (*"the previous story of this session yielded nothing at extraction"*). Arming it on a **first** pass
   injects a false statement about the input, or requires new neutral wording, which is **new prompt
   text** — precisely the class of change §3.1 makes delicate.
2. **It is not "no new mechanism".** There is no first-pass caller; G is a new call site plus that premise
   decision.
3. **It is not "a second S1 call".** It is a second **full arm** — S1 → S2 → S2.2 → VET — and the shipped
   items are the **union of both arms**, so it changes *what is captured*, not only what it costs.
4. **⚠️ Its one document measurement points AGAINST pack policy winning.** Re-narrate fired on 4 of 122
   measured rows; of the **2 document** rows, **both recorded `narrative first`** — the emphasis-emitted
   second narrative was judged **not strictly better**. That is the only existing empirical evidence on
   A3, and its sign is negative.

**⇒ G is demoted from "cheapest experiment" to "a measured, negative prior".** The genuine minimal
experiment is §10 #3 — **render the composed S1 prompt with `product-strategy` installed and read it**.
That needs **no code**, no new call site, and no false premise, and it answers the question A3 actually
asks (does the pack block win against the prohibition as text).

---

## 5. Adversarial test — the strongest reasons NOT to build this

### 5.0 The recommendation's own weakest point (stated first)

**B can succeed mechanically and still not fix the problem.** The packs mark *"meeting logistics",
"assignment logistics", "approval logistics"* as **ephemeral** — the hand-off and approval steps that
**are** a business process's operating model — and none declares an approval/hand-off **step list** or a
role→responsibility partition. A reader who fixes the *mechanism* and not the *content* would ship a
prompt that composes correctly and a vocabulary that still discards the answer. **That is why B′ is not
optional, and why the eval must grade A-class items rather than "did the prompt change land".** ⚠️ **But B′ is split (see §4): only its rule half (5a) is in-scope.** So the honest form of this claim is *"the **rule** half is not optional"* — if 5a alone does not close the gap A8 names, that is a **finding to report** and the step-list half is the **reopen's** case, not this epic's work.

### 5.1 The remaining reasons, argued straight

1. **The binding cause may not be the instruction at all.** `_S1_MAX_TOKENS = 1500` with 68 % of documents
   needing two S1 calls (§2.2) is a *capacity* bound. If the operating model is lost to compression,
   changing the instruction buys little. **Unmeasured.**
2. **S1's layer ordering** demotes events to *"secondary"* — and a business process is largely events.
   The filter may be upstream of the sentence everyone is arguing about.
3. **`ANTI_ROUTINE_EXCLUSION` may be the real deleter at S2/S4**, and a granularity change does not touch
   it. A "true but routine" status update is exactly what an operating model looks like to that rule.
4. **The eval is the expensive half, and a weak eval is worse than none.** Gold sets need graders,
   agreement and power. **The ladder is one annotator's judgement, unvalidated** — and if it becomes the
   gold set, the eval grades against itself. This circularity is real and Scope must break it (a second
   annotator, or a disjoint held-out set).
5. **Mid-rebuild risk.** The extractor is documented as mid-rebuild (S4 deleted, S1.5 deleted, S6a newly
   homed). Changing S1's contract now may collide with in-flight step work.
6. **The highest-leverage option may be illegal.** If label-keyed profiles (A1) are the right answer, the
   work is gated on owner time in a reopen, not engineering time.
7. **Sample bias.** The ladder's three sources are unusually decision-dense. Real business sources (CRM
   exports, decks, minutes) may be handled better — or far worse.

**What survives all seven:** the problem is real — a global, non-overridable process filter exists in three
stage contracts; the median document has **no raw fallback** in S2/S4; and the packs' own policies discard
the coordination steps. **What does not survive** is the brief's mechanism, or any claim that the
instruction is *proven* to be the binding cause.

## 6. Opportunity cost

Next-highest-leverage alternative in the same lane: **measure what the pipeline already loses on the
sources it is tuned for** — cheaper per unit of information, and it de-risks this epic as a side-effect.

Second: the storage/volume levers (`#4899` salience gate, `S6a` embed-decision), worth ~2× mechanically and
paying on both the bill and search quality. **The tension is real and not hidden: more retention (this
epic) and less volume (the storage work) pull in opposite directions**, and the reconciling variable is
*what counts as noise* — which is what this eval would define. **That is the strongest argument *for* this
epic: it produces the definition the other work needs.** ⚠️ **But "needs" is not "is blocked on": no
recorded decision makes the storage work wait for this epic.** That distinction is why §7 says urgent-on-
value rather than blocking.

---

## 7. Eisenhower placement

| | Urgent | Not Urgent |
|---|---|---|
| **Important** | **← Do now (placed here), bounded to a one-day probe** | |
| **Not Important** | Delegate | Eliminate |

**Placement: Important · Urgent → Do now — bounded.**

**Justification:**

- **Important — genuinely.** Seven business/dev packs ship. *(relayed)* — *"over filtering is pretty bad as
  it makes our recall benchmark drop and users get immediately annoyed, while memory being maxed is a
  problem but less quick to anger customers."* And §2.1/§2.4 make the case **stronger** than the brief did:
  no raw fallback for the median document, and the packs' own policies discard the coordination steps.
- **Urgent — on value, not on blocking.** The storage work's reconciliation *needs* this epic's definition
  of noise (§6); **nothing records the storage work as blocked on it**, and I will not manufacture that.
  The urgency is that a wrong definition of noise propagates into work that is already moving.
- **Bounded, which is what makes the label honest.** The **probe** is Do-now and costs about a day; the
  **build** is gated on it. If the probe shows the loss is capacity-bound (`_S1_MAX_TOKENS`) or
  `ANTI_ROUTINE`-driven, the epic's *change* moves and the eval's design changes — but the epic's *value*
  does not, because the eval is what locates the cause.

---

## 8. Profit growth alignment

```text
S1 stops deleting the operating model on business sources
  → S2/S4 populate the business packs' kinds (delivery chain, decisions + reasoning, rules,
    campaigns, mandates) instead of a summary
  → search and answers return "why did we choose X", "who owns this", "what did we reject"
  → the user's agent behaves like it knows the business (the actual product claim)
  → trust → retention → expansion seats
```

**Second, defensive chain:** the owner reports that over-filtering drops recall and annoys customers
immediately *(relayed)*. ⚠️ **I withdrew a cycle-1 claim that "recall is a launch-gating metric":** this
repo's architecture doc says the opposite about recall specifically (*"no volume target, no recall floor
and no node budget anywhere in this document … do not cite it to demand a retention floor"*), and
"launch-gating" is reserved here for P0-blockers. The honest version: **the owner reports recall damage as
a customer-visible failure mode; there is no recorded recall floor to gate against.**

**Order of magnitude: $100s–$1000s/month if business-document memory is *adopted*; $0 if it is not.**
⚠️ **Confidence: LOW.** The segment is not hypothetical — **seven packs are shipped and sold, so it exists
by construction; the bet is on *adoption*.** The missing inputs are two, and the second is structural: any
evidence that a customer captures business documents **and, separately, that a captured document reaches
extraction — the production batch route embeds and files without extracting today (§2.3, A2b), so the
chain runs through the capture path until that is wired.** A reader of this section alone should not
conclude "adopt → value flows". I will not dress either gap up as a measured number.

**Faster path?** Possibly **A1** (label-keyed profiles) — permitted, cheaper in blast radius, and gated on
owner time rather than engineering time. That is a live alternative for Scope, not a settled answer.

---

## 9. Strategy Alignment Decision

**Feature:** Operating-model extraction, with an eval proving it.

**Decision:** **PROCEED.**

The epic's **problem** is validated: a global, non-overridable process filter exists in three stage
contracts, the median document has no raw fallback, and the packs' own policies discard the coordination
steps. **PROCEED** hands off to Research, which now begins with **two live mechanism candidates (B + B′'s rule half 5a,
A1)** instead of the one the brief named.

> ⚠️ **A deliberate departure from the skill's routing, recorded here with its reason.** `epic-align`
> defines a closed set (`PROCEED | DEFER | ELIMINATE | REDIRECT`) and routes `REDIRECT` to **stop the
> pipeline before research**. I considered `REDIRECT` — the brief's mechanism *is* refuted — and I did not
> use it, because **stopping is the wrong next step**: the problem is validated, and *which mechanism
> survives* is precisely what Research exists to resolve. Using `REDIRECT` here would conflate "the
> approach needs replacing" with "the epic needs replacing". **The rejection of A2 and the axis question
> are carried forward as explicit Scope-gate surfaces (§11), not buried as an implementation note.** This
> departure is flagged for the verifier to overrule if it disagrees.

**Alternatives considered:**

1. **A1 — shape-keyed labels/units** — **live**: permitted by the ruling's own constraint 1; unbuilt; Scope weighs it against B.
2. **A2 — shape-keyed prompt text** (the brief) — rejected: forbidden by the 2026-11-10 ruling; adoption over a decision is never the route.
3. **B + B′'s rule half (5a) — per-pack domain policy displacing a global default, plus the rule content to displace to** — recommended; B alone fails on §5.0, and the step-list half (5b) is **out of scope** (forbidden; reopen `#11081`). B′ alone is alternative E.
4. **C — fix `docs_miner`** — demoted: documents are **filed** on a batch/indexer path that **embeds and files without extracting** (§2.3); the evidenced extraction route is the measurement arm, and wiring a production one is the open prerequisite (A2b), not a footnote.
5. **D — stop filtering at S1** — rejected as primary, kept as fallback.
6. **E — `valueGate` keep-lists only** — rejected: addition cannot cancel a global prohibition.
7. **F — chunk/context size (`#14927`)** — rejected for chunk size; **the 1,500-token S1 output cap is a separate, live capacity hypothesis.**
8. **G — arm `#11002`'s emphasis on the first pass** — demoted to a measured negative prior (§4.1): new call site, a false premise, a second full arm, and its one document measurement kept the first narrative.

**Profit impact:** chain above; **$100s–$1000s/month on adoption**, **$0** without it. **Confidence LOW.**

**Eisenhower placement:** **Important · Urgent → Do now, bounded to a one-day probe**, with the build gated
on the probe; "urgent" argued on value-propagation (§7), not on a blocking record.

**Key assumptions:**

| id | assumption | confidence | validation |
|---|---|---|---|
| **A1** | The `S1_TMPL` process paragraph is the **binding** cause of operating-model loss | **LOW-MEDIUM** | the eval; **competitors in scope**: `_S1_MAX_TOKENS = 1500` (68 % of docs at two calls), S1's EVENTS-secondary layer ordering, and `ANTI_ROUTINE_EXCLUSION` at **S2/S4** |
| **A2a** | Documents are **extractable** through `extract_session_v2` | **HIGH** | evidenced: the measurement arm in `14277` (100 doc rows, per-doc `s1.calls`) |
| **A2b** | A **production** document route reaches extraction | **FALSE AT THIS HEAD** | `_batch_item_runner` → `_index_process_unit(llm_model=None)` embeds and files, never extracts; `batch_ingest.py` says wiring extraction *"DOES need a second change"* (`#14415` P3). **Wiring it is a prerequisite for the eval** (§11 surface 6). |
| **A3** | A pack's `memory_granularity` can **displace** a global default in practice | **LOW-MEDIUM** | **the minimal test is reading the composed prompt** (§10 #3), no code. ⚠️ Prior is **negative**: the only document measurement of the emphasis arm kept the first narrative (§4.1). ⚠️ And the **compact render story-gates granularity to `dev:`/`product-strategy:` triggers**, so for marketing/venture/IPM/PM/agent-ops it may never reach S2. |
| **A4** | Lifting the literal into an overridable core default is **inside** the carve-out | **MEDIUM-HIGH** | the carve-out protects domain policy and forbids source-shaped instruction, and warns that *"the carve-out is about CONTENT, not the declaration site"* — so B is safe, but B must not host source-shaped text. **A new displacement rule is neither permitted nor forbidden → owner ruling (§11 surface 2).** |
| **A5** | An eval can be built cheaply enough to be trusted | **MEDIUM** | the ladder seeds the gold set; grading design is Scope's. ⚠️ **Circularity risk: ladder-as-gold-set grades itself — Scope must break it.** |
| **A6** | Missing an A is far worse than capturing an E — so the metric is weighted | **HIGH** | owner-stated decision; treat as given, code it asymmetrically |
| **A7** | Chunk size is not the dominant cause | **MEDIUM-HIGH** | true of `chunk_size`; ⚠️ **explicitly NOT claimed of `_S1_MAX_TOKENS`** |
| **A8** | The packs' durable lists express the operating model | **PARTLY FALSE TODAY** | they name the flow and ownership; they mark the coordination steps ephemeral and declare no hand-off step list. **B′ was to close this.** **5a addresses the rule; the step-list half (5b) is out of scope — so A8 is only PARTLY closeable inside this epic** (the residue is the reopen's case). |
| **A9** | The ladder's three sources represent the source class | **LOW-MEDIUM** | add at least one non-decision-dense business source at Scope |

**Recommendation:** Proceed, and spend the first day **locating the cause rather than fixing it** — read
one real S1 story for a real business document, **render the composed S1 prompt and read the pack block
against the prohibition** (A3, no code), and check whether the 1,500-token cap or `ANTI_ROUTINE_EXCLUSION`
is doing the deleting. Then scope **B′'s rule entries (5a) before B**, because a mechanism with nothing to
displace *to* is the failure mode this epic is most likely to ship. ⚠️ **The step-list half (5b) is NOT scheduled here** — it is forbidden by the 2026-11-10 ruling and is the reopen's case; surface 2 rules on A4 (whether the rule edit is domain policy), not on 5b.

---

## 10. What Research must settle (hand-off)

1. **Locate the cause (A1).** Read one real S1 narrative for a business document with a business pack
   installed; compare against the source. Instruction, cap (`_S1_MAX_TOKENS`), layer order, or
   `ANTI_ROUTINE`?
2. **The 8,000-char transcript cap.** Quantify the share of the target source class that falls over it.
   ⚠️ **Do not reuse 9/50 as that share:** the 9/50 measured in `14343` are the **under-cap** documents that
   *carry* the `SOURCE TRANSCRIPT` block — the other ~41 are over-cap and carry none. The number to produce
   is the over-cap share of the class we intend to serve.
3. **The composed prompt (A3 — the minimal experiment).** Render S1 with `product-strategy` installed and
   show the pack block and the prohibition co-occurring. **The pack block renders *before* the
   prohibition**, so ordering is arguable and must be observed, not assumed.
4. **The compact-render gate.** Which packs' granularity survives to S2 under compact render, and does the
   `dev:`/`product-strategy:` trigger list leave the business packs out?
5. **`#11002`'s measured verdict.** Why did the emphasis arm keep the first narrative on both document rows,
   and what does that imply for A3? (Declared as a negative prior, not an open hope.)
6. **A1's legality and shape.** Are label-keyed profiles genuinely permitted (labels/units), and what
   label set would a business document need? Ask the contradiction question **before** weighing fit.
7. **`#11628` / `is_active_for`** — arming `extraction.sourceTypes` (no production caller today): a legal
   label/unit lever, or prompt text by another name?
8. **The eval's feasibility** — gold-set size, a **second annotator** or held-out set to break the
   ladder-grades-itself circularity, and the smallest run that can detect an A-class difference.
9. **A route to run the eval on (A2b).** The production batch/indexer route embeds and files but does
   **not** extract (`#14415` P3). Establish what the eval executes against — the capture path with a
   document as one turn, or a newly wired route — and size that work, because it is a prerequisite.

## 11. Surfaces for the Scope gate (owner decisions, in priority order)

1. **The axis** — per-source (as `#14936` records) or per-pack (+B′'s rule half, 5a)? If per-source *prompt text*, the
   route is a reopen of `#11081`; do not build in the meantime.
2. **A4's judgement** — is "de-emphasize process" *domain policy* (allowed → overridable core default) or
   *source-shaped instruction* (forbidden → reopen)? **B and 5a are gated on this; 5b is not gated here — it is FORBIDDEN and lives in the `#11081` reopen.**
3. ~~**The content** (B′) — which coordination steps become durable, and in which packs~~ — ⛔ **this surface
   no longer exists**; see the note below the list.
4. **The metric** — confirm the asymmetric weighting, and rule on the ladder-as-gold-set circularity.
5. **A1 vs B** — if label-keyed profiles are permitted and cheaper, is B the right change at all?
6. **The eval's substrate** — the production document route does not reach extraction today (§2.3). Rule
   whether wiring it (`#14415` P3) is in this epic, a dependency epic, or satisfied by the capture path.

⛔ **Surface 3 (the content, B′) is SUPERSEDED, not open.** Align scheduled the named coordination-step
entries here as an owner surface. **Scope resolved it against the record:** the *durable/ephemeral rule*
half is in-scope (scope 5a) and the *step list + role→responsibility partition* half is **forbidden** by
the 2026-11-10 ruling — it names *"a call's action items"*, *"whichever pack declares it, and however the
pack names its domain"* — and is deferred to a **reopen of `#11081`** (scope 5b). **Do not schedule 5b
from this document.** See `2026-12-01-issue-14936-epic-scope.md` §1 item 5 and §9 D2–D3.

## 12. Non-goals carried forward (owner-set, relayed unless noted)

- **Agent traces are OUT.** *"agent traces would be a different pack or maybe a different product than
  tortoise"* *(relayed)* — they may appear only as an explicitly argued regression control.
- **Do not summarise everything.** *(relayed)* *"we don't need to summarise everything, we want the
  business logic / operating model"* (the second half is in `#14936`'s body).
- **Do not batch sources**, do not touch `compile_stories`, do not tune chunk size before the scope fix.
- **Asymmetric loss function** — a run that drops A items and filters all the noise is a **FAIL**, not a
  trade.
- The ladder (`docs/evidence/14936/granularity-ladder.md`, **150 rows: A 65 · B 26 · C 42 · D 10 · E 7;
  C = 42/150 = 28.0 %**) is an **input** to Research/Scope, not the design.

---

## Appendix — review cycle log

**Cycle 1** (fresh-context verifier): **ISSUES** — 11 findings (5 × P1, 6 × P2). All fixed.
**Cycle 2** (fresh-context verifier): **ISSUES** — 9 findings (5 × P1, 4 × P2). All fixed.
**Cycle 3** (fresh-context verifier): **ISSUES** — 8 findings (2 × P1, 5 × P2, 1 × P3), plus one advisory
not counted. All fixed.
**Cycle 4**: see below.

### Cycle 1

| # | finding | fix |
|---|---|---|
| 1 | P1 — wrong "S2 twin": the class-level filter is `ANTI_ROUTINE_EXCLUSION`, not the token list | §2.1 row 2 rewritten; S4 restatement added |
| 2 | P1 — `_SOURCE_TRANSCRIPT_CAP = 8000`; only 9/50 docs carry the block, so the loss is total, not degraded | §2.1 row 3 rewritten; **strengthens** the case |
| 3 | P1 — A1 missed `_S1_MAX_TOKENS = 1500` (68 %) and S1's layer ordering | §2.2 added; A1 lowered to LOW-MEDIUM; F narrowed |
| 4 | P1 — "the packs already say the right thing" is false | **withdrawn**; §2.4 rewritten; **B′ added**; §5.0 added |
| 5 | P1 — the redirect reverses #14936's recorded scope silently; the owner quote is unrecorded | §3.2 + §3.3 added; §11 surface 1 |
| 6 | P2 — A's rejection was over-broad (ruling forbids text, not the shape axis) | **split into A1 (live) / A2 (rejected)** |
| 7 | P2 — placement contradicted §6/§9; trigger was circular | placement → Do-now, bounded to a probe |
| 8 | P2 — C mis-founded; evidence already on disk | C **demoted**; the unclosed runner hop declared (§2.3) |
| 9 | P2 — A3 ignored the shipped `emphasis` seam and the compact-render gate | alternative G added; A3 failure mode recorded |
| 10 | P2 — "recall is launch-gating" contradicts the arch doc | **withdrawn**; §8 reframed to adoption |
| 11 | P2 — factual drift (C share, arch-doc locators belong to another pin, pack counts) | corrected; locator discipline note added |

### Cycle 2

| # | finding | fix |
|---|---|---|
| 1 | P1 — **the ladder's distribution table was wrong** (A 65 / C 42 / D 10 / E 7; S2 = 58, S3 = 47), and the align doc propagated it | **recounted from the rows in code**; ladder table + §12 + this line corrected to **A 65 (43.3 %) · B 26 · C 42 (28.0 %) · D 10 (6.7 %) · E 7 (4.7 %)**, S1/S2/S3 = 45/58/47; the ladder now carries the recount command so it cannot drift again |
| 2 | P1 — "no shipped pack declares actors/process/hand-offs durable" is false | §2.4 rewritten to the **precise** claim: flow + ownership are durable (the four-pack figure quoted here was itself wrong — corrected to **five** in cycle 3 #4); the **coordination steps** are ephemeral; no pack declares a hand-off **step list** or a role→responsibility partition. **B′ becomes a targeted edit, not a rewrite.** |
| 3 | P1 — `packs/_template` has **no** `memory_granularity` key; the quoted line is a **comment** | removed from the "verified declarations" block; carried as prose (*"the template's example teaches the same register"*), labelled a comment |
| 4 | P1 — `PROCEED — with a REDIRECT` is not a legal token; the skill routes REDIRECT to *stop* | **Decision is now `PROCEED` alone**, the brief's mechanism is recorded as refuted, and the departure from the skill's REDIRECT routing is stated **with its reason** and offered to the verifier to overrule (§9) |
| 5 | P1 — alternative G was mischaracterised on four counts, and its measured verdict was omitted | §4.1 added: new call site, a premise that is false on a first pass, a second **full arm** with unioned items, and **both document rows recorded `narrative first`** — a **negative** prior. G demoted; the minimal experiment becomes reading the composed prompt (§10 #3) |
| 6 | P2 — mis-located measurements; ANTI_ROUTINE named as "in S1 itself" | 3.98/1.68 → `14343-amplify/decomposition.md`; 68 % → `README.md` (cold arm; warm 64 %); `batch_ingest.py`'s constant identified as spend, not calls; §2.2 rewritten (layer ordering in S1, `ANTI_ROUTINE` at S2/S4 with its own "S1 deliberately does not get it" header); **A2 → MEDIUM-HIGH** with the untraced runner hop declared |
| 7 | P2 — two owner quotes presented as recorded though dispatch-only | both marked *(relayed)*; §3.3 applies DECISION RELAY to **all three** |
| 8 | P2 — B′ without B **is** alternative E | stated in §4 row B′ and §9: B′ is *written, not shipped*, until surface 2 rules |
| 9 | P2 — "Urgent" rested on an unsourced blocking claim | §7 + §6 corrected: the storage work **needs** this epic's definition but **nothing records it as blocked**; urgency argued on value-propagation instead |
| 10 | P2 (advisory) — A4's route should cite the "content, not declaration site" clause | §3.1 #3 rewritten around that sentence, including that moving text into a pack does **not** launder it |
| 11 | Evidence gap — no `WORKTREE-REPORT.md` at the worktree root | noted; the lane's report is init'd and updated at exit |

### Cycle 3

| # | finding | fix |
|---|---|---|
| 1 | **P1 — the batch/indexer route does NOT reach `extract_session_v2`**; it embeds and files, and `batch_ingest.py` says wiring extraction *"DOES need a second change"* (`#14415` P3). My "untraced residual" misnamed the symbol and understated the gap | §2.3 rewritten around what the code says; **A2 split into A2a (extractable — HIGH, evidenced) and A2b (production route reaches extraction — FALSE, unwired)**; the wiring added as **§11 surface 6** and **§10 #9**, a prerequisite for the eval |
| 2 | P1 — the C-row family partition named **19 of 42** rows while claiming to cluster all 42 | replaced with **ten families that partition all 42** (verified: 42 named, 42 rows, no missing/extra) |
| 3 | P2 — the recount command reproduced only the lane totals, not the per-source split that actually drifted | extended to bucket by row ranges and print per-source `Counter` + C-share; **verified it reproduces every figure in the table** |
| 4 | P2 — three different counts for the same pack set ("three", "four", "five") | one count, with names: **five packs** declare a durable fragment; the fragments are listed; the coordination steps are the ephemeral half |
| 5 | P2 — the "minimal experiment" cross-reference pointed at §10 #4 (the compact-render gate) | both body references → **§10 #3** |
| 6 | P2 — the per-pack quote was located to §3.2, which does not contain it; and §12 dropped the `(relayed)` marker | quote now sits in §3.3 where it is argued (§3.2 states the recorded scope it bears on); `(relayed)` added in §12 |
| 7 | P2 — `WORKTREE-REPORT.md` exists but records nothing, and the ladder claimed it did | ladder sentence corrected to *"`check` refuses it with `no-suites` — declared, not hidden"*; the report is annotated and re-written at exit |
| 8 | P3 — "100 doc rows × cold/warm" reads as 200; the 64 % warm figure had no locator | "*100 doc rows (50 cold + 50 warm)*"; 64 % cited to `measurements.jsonl` |
| 9 | (advisory) — §2.4's *"appear nowhere as a set"* is unfalsifiable | replaced with the §5.0 form: no pack declares an approval/hand-off **step list** nor a role→responsibility partition — checkable |

### Cycle 4

| # | finding | fix |
|---|---|---|
| 1 | P2 — §4 row C and §9 #4 still made the *positive* "batch/indexer path" claim, citing §2.3 for the proposition §2.3 refutes | both replaced: documents are **filed** on that path, which **embeds and files without extracting**; the evidenced extraction route is the measurement arm and a production one is the open prerequisite (A2b) |
| 2 | P2 — the ladder's `WORKTREE-REPORT.md` sentence was false on both halves ("the tool cannot" — it has `note --not-done`; "records that by hand" — it recorded nothing), and the report's file list predated both deliverables | the note was **actually written with the tool**, the report **re-rendered** (both deliverables now listed), and the ladder sentence rewritten to say what is true: 0 suites, the note gives the reason, `check` refuses with `no-suites`, **declared not hidden**. ⚠️ **Superseded by the lint-fix cycle:** that report was absent when the `docs` check's findings were fixed, and the report now records the lint/baseline runs (all exit 0) with `check` → `VALID`; the ladder sentence was rewritten again to say so **without restating a count** — the report is the record. The claim *"no test suite can fail on these files"* is unchanged and is the one that matters |
| 3 | P3 — §8 named only one of the two missing inputs | added A2b: a captured document must also **reach extraction**, which the production batch route does not do today |
| 4 | P3 — a second pack count ("four") survived in the Appendix | corrected to **five**, with a note that the four-pack figure was itself wrong |

### Cycle 5

| # | finding | fix |
|---|---|---|
| 1 | P3 — the review log's own counts contradicted the review log (front matter said "3" cycles while four were logged; cycle 3's P2/P3 split was 5/1, not 4/2) | **the counts are DELETED, not incremented** — a self-referential process count re-stales on the next append (the same failure the pack-count rows chased four times). The front matter now points at the Appendix; the prose says "every review cycle logged in the Appendix"; cycle 3's split is corrected to 5 × P2 / 1 × P3 with the advisory row explicitly not counted |

### Cycle 6 — post-hoc review at the PR's final head (fresh context)

| # | finding | fix |
|---|---|---|
| 1 | P2 — a present-tense *"verified"* claim that is false at the head this was reviewed: *"`#14936` has **zero comments**"* appears at §0 and §3.3, while the issue now carries **four** comments, two of them DECISION RELAYs (the relay this document asks for in §3.3) | both sites dated to their **2026-12-01** measurement, with the current state stated: four comments, the relay posted (`7484407697` + its correction), so *"relayed, not recorded"* is now history rather than the issue's present state |

**The finding is a staleness, not an error of fact:** the statement was true when it was measured, and the
document's own §3.3 ask is what made it stale. No conclusion changes — the three owner statements were
relayed, and they are now recorded on the issue.

### Cycle 7 — second post-hoc review at the PR's head (fresh context)

| # | finding | fix |
|---|---|---|
| 1 | P2 — the Cycle-4 row 2 asserted as a *current* state that the `WORKTREE-REPORT.md` note was written and `check` refuses with `no-suites`; at this head the report records lint/baseline runs and `check` exits **VALID** (the earlier report was absent when the lint fix began, so it was re-initialised) | the row now marks that account **superseded**, states what the report holds now **without restating a count** (the report is the record), and keeps the claim that matters — *no test suite can fail on these files* |
| 2 | P2 — *"there is no `CHUNK_SIZE` symbol"* is false in the tree: `tests/eval/write_path/raw_vs_narrative.py:57` defines `CHUNK_SIZE = 50` | scoped to what was actually verified: no `CHUNK_SIZE` symbol **on the production path**, with the eval harness's own definition named |

**Both are narrowing, not retraction:** the propositions the document argues on (chunking is a parameter
default in `40-60`; no suite covers these docs) are unchanged.

### Cycle 8 — third post-hoc review at the PR's head (fresh context)

| # | finding | fix |
|---|---|---|
| 1 | P2 — the Cycle-7 row 1 fixed a stale count with **another count** (*"the report records four runs"*), which went stale the moment a fifth run was appended | the count is **removed** from all three sites (this row, Cycle-4 row 2, and the ladder sentence): the report itself is the record, and any total restated in prose re-stales on the next append |

### Cycle 9 — fourth post-hoc review at the PR's head (fresh context), 2 findings, both fixed

| # | finding | fix |
|---|---|---|
| 1 | **P2 — the Research hand-off inverted the one direction correction this epic rests on.** Item 2 said *"Quantify the share of the target source class that falls over it (already 9/50 in `14343`)"* — but the 9/50 are the **under-cap** documents that *carry* the `SOURCE TRANSCRIPT` block; the other ~41 are over-cap and carry none. This is the last live site where the inverted direction survived (Scope §7.1 and the S1 evidence both state it correctly) | item 2 now forbids reusing 9/50 as the over-cap share and names what the number must measure |
| 2 | P2 — the staleness note called the **correction** one of the two DECISION RELAYs. By its own headings, the DECISION RELAY comments are `7334491349` and `7484407697`; `7484525921` is *"CORRECTION to the relay above"*, and `7328560624` is the 2026-12-01 status comment that carries the first relay | both sites name the four comments by id and by their real role |

**Both are the same class as cycles 6–8 — a claim left standing in a section a correction did not revisit —
and finding 1 is the one that mattered:** it is the only place where the direction of the measured defect was
still stated backwards, in the *hand-off* rather than in the argument.

### Cycle 10 — fifth post-hoc review at the PR's head (fresh context), 1 finding, fixed

| # | finding | fix |
|---|---|---|
| 1 | **P2 — the ephemeral enumeration listed three packs and omitted `venture`**, which its own manifest declares ephemeral (*"Ephemeral: meeting logistics, attendance, scheduling, pleasantries…"*, `packs/venture/manifest.yaml:496`). Because the block immediately above lists `venture` among the packs with a **durable** fragment, a reader comparing the two concluded `venture` treats meetings as durable — the opposite of its manifest, and of what this PR's own S1 evidence (§4: *"four name coordination steps as ephemeral"*) and research brief both count | `venture` added to the block, with a note that it appears in **both** blocks (durable *ownership*, ephemeral *meeting logistics*) and that the earlier three-pack form inverted its meaning |

**This is why the finding matters more than its severity suggests:** the epic's claim is that the *coordination
steps* are ephemeral while *flow and ownership* are durable. A block that hides one pack's ephemeral half
undercuts the exact distinction being argued — and it was the last place in the set where that distinction read
wrongly.
