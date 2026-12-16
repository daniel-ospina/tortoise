---
title: "Epic research brief — operating-model extraction, with an eval proving it (#14936)"
type: research
domain: capability
doc_status: draft
created: 2026-12-01
ownedBy: epistemic-team
subjects.team: organisation-design-team
aboutObjects: "#14936, extractor granularity contract, ontology packs, eval"
aboutSubjects: tortoise-extractor
governingAgreement: "#14936"
---

# Epic research brief — operating-model extraction, with an eval proving it

**Stage:** 2 of 6 (Research). **Gate:** verifier.
**Inputs:** the Align decision (`2026-12-01-issue-14936-epic-align.md`, whose Appendix logs a review cycle
per round — every one returning findings, all fixed — see it for the count rather than here) and its review
cycles; the classified ladder (`docs/evidence/14936/granularity-ladder.md`, 150 rows); the measured S1
prompt (`docs/evidence/14936/s1-composed-prompt.md`).

> **Findings date:** 2026-12-01
> **Brief status:** complete for Scope, and **re-reviewed** — the convergence cycle's 7 findings are
> tabulated below (*Review — convergence cycle*); cycle 1's 12 were fixed in place and are **not**
> tabulated anywhere in this brief, so the split is stated rather than implied. ⚠️ **The
> convergence cycle reversed one of cycle 1's corrections**: the ConInstruct recency claim IS in the
> source's full text, and cycle 1 had verified only the abstract. **Three** questions are declared **open**
> rather than answered (§6): the customer ingestion route, what the model actually *does* with the collision,
> and how much of the loss is capacity rather than content.

---

## Executive summary — the finding that reframes the epic

**The operating-model loss is a NEGATIVE SPACE with a word overlap, not a contradiction and not a missing
capability.** An earlier revision of this brief called it a "lexical collision" and argued the prompt told
the model three times that the operating model is logistics. **Review refuted that over-claim**, and the
accurate version is narrower and better:

**What the prompt already does right.** It reserves a durable slot for *"how the org works"*, *"workflow
rules"* and *"conventions that future sessions must know"*; the core rule **glosses** its own use of
"logistics" as *"ids, hashes, and ephemeral counters not central to a decision"*; and a **dominance rule**
adjudicates across packs — *"keep it if ANY domain considers it durable"*. The prompt is internally
coherent.

**What it never supplies.** No pack declares an approval/hand-off **step list** or a **role →
responsibility partition** as durable. The durable fragments name the *flow* and the *ownership*; the
coordination **steps** are named only as *"meeting logistics"*, *"assignment logistics"*,
*"approval logistics"* — and **the example set that would teach the model what a durable coordination step
looks like is 100 % coding artefacts** (`bash` child processes, `setsid`, `pytest-timeout`, fractal
fields). **Measured evidence: `docs/evidence/14936/s1-composed-prompt.md`** (claim status: the prompt text
is MEASURED; the diagnosis is INFERENCE about model behaviour).

**Consequence for the change — and the two levers differ in permission:**

- **The example set is the highest-leverage lever and it keys on nothing.** De-biasing four coding examples
to span domains is core prompt text varying by **neither** source type **nor** pack, so it cannot violate
the source-keying prohibition — **permitted by construction.**
- **The packs' wording is a content edit and is GATED.** Naming the durable thing instead of counting it as
  *"approval logistics"* is **domain** policy — the permitted half of the carve-out — but the Align doc
  gates it on an owner ruling (Scope surface 2), and it is **written, not shipped**, until that rules.

⛔ **Two competitors are unresolved and are registered below; if either dominates, a content fix reduces
the loss rate without closing it:** the **1,500-token S1 output cap** (68 % of documents take two S1
calls), and the recorded owner correction that *"how much we remember is a storage question, not an
extraction question"* — i.e. the durable fix is the write-time gate, not the prompt.

---

### Strategy Context

**The product promise the epic protects.** Tortoise sells typed memory, and **seven ontology packs ship**
(`product-strategy`, `marketing`, `agent-ops`, `dev`, `venture`, `investment-portfolio-manager`,
`project-management`). Five are business-domain. Shipping vocabulary for a source class the extractor may
be filtering is a promise made — that is the strategic case, independent of any single measurement.

**The owner's constraint, restated:** the goal is not summarisation, it is the **operating model**;
over-filtering is worse than over-retaining, because recall loss annoys customers immediately while storage
pressure annoys them slowly. *("we don't need to summarise everything, we want the business logic /
operating model"; "over filtering is pretty bad as it makes our recall benchmark drop … while memory being
maxed is a problem but less quick to anger customers" — relayed in this lane's dispatch; `#14936`'s body
carries the first.)*

**Competitive context (in-repo, already graded — not re-researched).** The extractor architecture doc
carries an eight-product measurement of whether systems key extraction behaviour on source type. The four
load-bearing rows: **Onyx** (~60 connectors) carries zero `DocumentSource` references on its normalised
path, with per-source prompts only on a federated path that produces no canonical unit; **mem0** runs one
prompt on the extraction call path; **Hindsight** computes a `fact_kind` and deliberately does not store it;
**Supermemory** dispatches on **file format** at parse time, not on a prompt. Grades are CODE-VERIFIED,
DOCS-STATED and INFERRED per cell, and an open reopen (`#11081` `6754938117`) contests two of them while
explicitly not challenging the conclusion. ⚠️ **Read as "what the decision says", not as settled
measurement** — that distinction is the arch doc's own instruction.

> Deduplicated: the eight-product comparison, the source-type prohibition and its `OVERRIDES:` marker are
> covered by `docs/architecture/EXTRACTOR-V4-ARCHITECTURE.md` → "What a source type may NOT vary". No fresh
> query was spent re-establishing them.

**Opportunity cost.** The storage/volume work (`#4899` salience gate, `S6a` embed-decision) pulls the
*opposite* way (less retention). The reconciling variable is *what counts as noise* — which this epic's
eval defines. That is the strategic reason to do it now rather than after.

### UX Pattern Research

There is no end-user UI in this epic; the "UX" is the **answer quality** a user experiences, and that is
where the pack vocabulary becomes visible.

- **The failure is silent, not loud.** ConInstruct finds that models detect conflicting constraints well
  (best average F1 91.5 %) but *"rarely explicitly notify users about the conflicts or request clarification
  when faced with conflicting constraints"* — so a user cannot tell a filtered operating model from one that
  was never there. [VERIFIED] <https://arxiv.org/abs/2511.14342>
- **A user's complaint would surface as "it doesn't know our process", not as "it filtered"** — which is
  why the eval has to grade the artifact rather than wait for a bug report.
- **The retrieval-side precedent** is parent-document / small-to-big retrieval: embed the small unit, keep
  the parent by ID, fetch it by walking up. Its analogue here is that the *verbatim source* is what should
  back an answer, and the source is what the narrative is derived from — so a filtered narrative removes the
  thing the answer would have quoted.
- ⚠️ **UX rating: LOW.** No new surface, no interaction change. The user-visible value is entirely
  "answers about our architecture/process are right".

### Workflow Pattern Research

**The pipeline's stages, and which one is upstream of everything** (verified in code, see the S1 evidence
file): `S1 NARRATE` → `compile_stories` (0.85 token-overlap dedup, keeps earliest) → `S2.1 EXTRACT` →
`S2.2 VET` → `S3 RESOLVE` → `S5 CONNECT` → `S6a EMBED-DECISION` → `S6 COMMIT`. **S1's narrative is what
S2 and S4 read**; the cap binds on rendered **characters**, while the median document is ≈5,211 **tokens** — and the
measured consequence is that only **9 of 50** documents carry a raw SOURCE TRANSCRIPT fallback at all
(`14343-amplify/decomposition.md`). Quote the 9/50, not a char/token comparison.

**Where the field puts the "what is worth remembering" decision.** Not in the extraction prompt.

- **mem0** extracts candidates, then reconciles each against existing memory with **ADD / UPDATE / DELETE /
  NOOP**, plus priority scoring and contextual tagging. [DOCS-STATED]
  <https://mem0.ai/library/agent-memory/memory-in-agents-what-why-and-how>
- A 2026 survey names **filtering** of *"outdated, redundant, or low-utility memories"* as one of five core
  management operations (beside connecting, integrating, transforming and updating). Its own dimensions are
  information extraction / management operations / storage structure / retrieval — **"contextual tagging" is
  mem0's vocabulary, not the survey's**, and is attributed to mem0 above. [VERIFIED — §5 full text; NOT in the abstract]
  <https://arxiv.org/abs/2604.01707>
- The standard axis is **memory type** (episodic / semantic / procedural), *not source type* — production
  write-ups gate on similarity, confidence, recency, access frequency and future utility. [DOCS-STATED]
  <https://mem0.ai/library/agent-memory/long-term-memory>

**⇒ Two workflow findings that constrain our design:**

1. **The field's safety net is the write-time reconciliation gate, not prompt cleverness.** Our stack has
   the same shape (`S2.2b` VET/DISCARD, `S6a` EMBED-DECISION). This supports treating prompt work as the
   *cheap first move* and the gate as the **durable** one — and it means a prompt-only fix is expected to
   reduce the loss rate, never close it.
2. ⛔ **Internal corroboration that contradicts a pure-extraction framing:** a held graph point records an
   owner correction — *"how much we remember is a storage question, not an extraction question; extraction
   produces fewer, denser items than it read"* (`pt_ecadf779ef77…`). Scope must not present this epic as
   the whole fix.

**No comparable ships per-domain in-prompt policy.** Across five queries, no published system was found that
serves multiple domains from one extraction prompt with per-domain durable/ephemeral policy keyed on a
domain or label. **That is an absence of evidence, stated as such** — it means the axis cannot be validated
externally either way, and it means our label-keyed option (A1) or pack-keyed option (B) is an engineering
choice validated by our own graph, not a research-backed one.

### Tech Stack Research

**What already exists in our stack (all re-verified this cycle):**

| seam | where | what it does today | status |
|---|---|---|---|
| `memory_granularity` (per pack) | `packs/*/manifest.yaml` → `master` → `_granularity_text()` | renders the seven packs' durable/ephemeral prose into S1 at **16 %**; reaches S2/S4 through the MEMORY GRANULARITY block | **shipped, populated** |
| `_pack_hints_text()` / `extraction.promptFragments` / `valueGate` | `pack_registry` → `_pack_hints_text()` | pack-authored instruction snippets + keep/drop lists | **shipped** |
| `extraction.sourceTypes` activation | `pack_registry.PackManifest.is_active_for` | declared and validated, **no production caller** (`#11628`) | **declared, unwired** |
| `run_s1(emphasis=…)` | `_renarrate_emphasis` → retry arm | re-narrates ONCE with the pack's granularity emphasised, unions both arms | **shipped, measured — and its one document verdict kept the FIRST narrative** |
| compact-render granularity | `_PACK_TRIGGERS` (`dev:`, `product-strategy:`) | under compact render, granularity reaches S2 **only** when the story matches those triggers | **shipped, fail-open for new packs** |

**What does not exist:** any `profile`, `source_profile` or per-source extraction configuration. Zero hits
repo-wide. The Align doc's A2b finding stands: the production batch/indexer route
(`_batch_item_runner` → `_index_process_unit(llm_model=None)`) **reads, embeds and files; it does not
extract**, and `batch_ingest.py` records that wiring extraction *"DOES need a second change"*
(**`#14431`**, open — *"a batch-ingested document is never extracted"*; provenance: `#14415` review round 5,
P3. ⚠️ **`#14415` is MERGED** — an earlier revision pointed readers at a merged PR as the tracker for
remaining work).

**Prompt-mechanics evidence that bears on the fix:**

- **Example distribution beats rule text.** Zhang et al., *Large Language Model Instruction Following: A
  Survey of Progresses and Challenges*, Computational Linguistics 50(3):1053–1095 (2024), on why
  demonstration prominence dominates: *"This prominence is perhaps because the LMs prefer to exploit the
  **more superficial aspects of the demonstrations** rather than the other complex contents"*
  (arXiv:2303.10475v4, instruction-learning section). [VERIFIED against the paper text]
  <https://direct.mit.edu/coli/article/50/3/1053/121669>
  ⚠️ **Corrected in review:** an earlier revision quoted a *search snippet* (*"sometimes disregarding
  detailed task definitions and favouring superficial patterns in examples"*) that **does not appear in any
  accessible version of this paper** — the note admitting only the snippet was read was the tell. The
  substance survives; the quotation is now the paper's own sentence, with title/venue/year so a reader can
  resolve it.
- **Position matters, and the middle is worst.** Few-shot accuracy swings from near-chance to near-SOTA on
  reordering alone [VERIFIED] <https://arxiv.org/abs/2102.09690>; information in the middle of a long context
  is the worst-used [VERIFIED] <https://arxiv.org/abs/2307.03172>. **Measured in the RENDERED prompt (6,811 chars): the pack block in the first third (its offsets are glob-order dependent — see the S1 evidence file), the core "logistics" gloss at 51.6 %,
  the per-domain dominance rule at 67.1 %, the durable permission at 75.1 %, and the prohibition LAST at
  83.2 %.** So the prohibition sits in the position the literature says is *best* used, with only an
  eight-point margin over the permission it must override.
- **Nominal priority is not honoured.** *"the widely-adopted system/user prompt separation fails to
  establish a reliable instruction hierarchy"*, and models show *"strong inherent biases toward certain
  constraint types regardless of their priority designation"*. [VERIFIED] <https://arxiv.org/abs/2502.15851>
- **Recency of a constraint raises its compliance — CONFOUNDED 2026-12-07, and the correction is the
  opposite of what an earlier revision said.** An earlier revision recorded that *"the paper text does not
  contain that claim"* and told future lanes not to cite it. **That was wrong** — it had verified only the
  abstract, while the claim is in the full text: »*"(2) OC is more likely to be followed when NC appears
  before OC rather than after it. This suggests that the later a constraint appears in an instruction, the
  more likely it is to be followed."* … »*"further reinforcing the idea that conflicting constraints
  appearing later in an instruction are more likely to be satisfied"* (ConInstruct, arXiv:2511.14342v2,
  analysis preceding §6). **The claim is restored as supporting evidence for this epic's recency argument** —
  and note the failure mode it exposes: an over-correction that suppresses real evidence is as wrong as an
  over-claim, and it is harder to notice because it reads as rigour.

**The operating-model schema the literature names** (for the eval's gold-set shape): *"control flow,
organizational roles, resources, **decision rules**"* (Process Mining Manifesto) and a prose-extraction
route covering *"process elements, **business rules, roles, responsibilities, outcomes, dependencies**"*,
including *"the identification of meaningful hand-offs"*. [VERIFIED]
<https://www.tf-pm.org/upload/1580737614108.pdf> ·
<https://publica-rest.fraunhofer.de/server/api/core/bitstreams/978fb060-a826-4f48-a5d0-d75186238b59/content>

**⇒ The reading that matters:** the literature's unit is *activity + role + decision right + hand-off +
rule + outcome* — **exactly the class our prompt tells the model is noise.** We do not lack a schema for
the operating model; our prompt labels the schema's own fields as droppable.

**Asymmetric-loss evaluation, which Scope must adopt:**

- LLM4SCREENLIT: *"standard confusion-matrix metrics … can mislead under the imbalanced, cost-asymmetric
  conditions"*; across 29 papers **"none of the five papers claiming workload savings priced
  false-negative cost"**; MCC and cost-weighted WMCC *"disagree on the best LLM in **55 %** of evaluable
  studies"*; and the Accuracy-best model *"loses **63.3 % of relevant"*** items. [VERIFIED]
  <https://arxiv.org/abs/2511.12635>
- The construction recipe: a value function with **separate FN and FP costs**, reporting **"lost evidence"
  (1 − recall)** as a headline, and preferring a chance-corrected cost-weighted metric over a bespoke score.
  [VERIFIED — abstract]
- Precedent for customisable utility/loss with different values on correct detection and FP/FN. [VERIFIED]
  <https://aclanthology.org/2006.amta-papers.27/>

**⇒ Without a cost-weighted metric the eval would very likely read GREEN with the bug intact**, because the
failure is false negatives on a minority class.

### Assumptions Register

| # | assumption | confidence | source | validation plan | carried from |
|---|---|---|---|---|---|
| 1 | The `S1_TMPL` prohibition is a contributing cause, not the sole cause | **LOW-MEDIUM** | Align assumption row 2 — three stage-level contracts (`S1_TMPL`, `S2_TMPL`'s token list, `ANTI_ROUTINE_EXCLUSION` at S2/S4) | the eval; also measure `_S1_MAX_TOKENS` (68 % of docs at two S1 calls) and `ANTI_ROUTINE` at S2/S4 | Align A1 |
| 2a | Documents **are extractable** through `extract_session_v2` | **HIGH** | `14277` (100 doc rows, per-doc `s1.calls`) | settled | Align A2a |
| 2b | A **production** document route reaches extraction | **FALSE at this head** | `_batch_item_runner` → `_index_process_unit(llm_model=None)`; `batch_ingest.py` `#14431` P3 | wire it, or run the eval on the capture path | Align A2b |
| 3 | Pack policy can displace a global default | **LOW-MEDIUM**, prior **negative** | in the RENDERED prompt the pack block sits in the first third (its offset moves with the pack glob order) and the prohibition is LAST at 83.2 %, with the durable permission at 75.1 % — an eight-point margin favouring the prohibition, and no code lets pack policy *compose with or displace* the global literal; `_renarrate_emphasis` kept the first narrative on the one document measured in both arms (n = 1 unique document — a thin signal, not a measurement) | move the policy adjacent to the prohibition and re-measure; do **not** rely on recency favouring a block that early | Align A3 |
| 4 | Relocating the filter into per-pack *domain* policy is inside the carve-out | **MEDIUM-HIGH** | arch doc: protects *"the domain's policy"*, forbids *"how to read this kind of source"*, and warns *"the carve-out is about CONTENT, not the declaration site"* | owner ruling (Scope surface 2) | Align A4 |
| 5a | De-biasing the **example set** is permitted and is the highest-leverage lever | **MEDIUM-HIGH** (permission **HIGH**; effect **MEDIUM**) | core prompt text keys on nothing → cannot violate a source-keying rule; example-distribution evidence above | A/B the example set in the eval | **NEW** |
| 5b | The word **"logistics"** is a real mechanism, not a coincidence | **MEDIUM-HIGH** | four separately-authored pack declarations share one register, verbatim (§4 of the S1 evidence) — the pack `_template` teaches it in a commented example | the eval's first experiment: swap the word, hold everything else | **NEW** |
| 6 | A cost-weighted eval can be built cheaply and trusted | **MEDIUM** | the recipe is published and simple (FN/FP costs, report 1−recall); gold set is the expensive part | Scope designs it; second annotator | Align A5 |
| 7 | Chunk size is not the dominant cause | **MEDIUM-HIGH** | true of `chunk_size` (`#14927`); **explicitly NOT claimed of `_S1_MAX_TOKENS = 1500`**, which is a capacity competitor | measure the cap separately (open question 3) | Align A7 |
| 8 | Missing an A is far worse than capturing an E | **HIGH** | owner decision; treat as given | code the loss function asymmetrically | Align A6 |
| 9 | The packs' durable lists express the operating model | **PARTLY FALSE** — flow and ownership yes; the coordination **steps** are called logistics | pack manifests, verbatim | the content edit (B′) | Align A8 |
| 10 | Three decision-dense documents represent the source class | **LOW-MEDIUM** | ladder's own caveat | add ≥1 non-decision-dense business source at Scope | Align A9 |
| 11 | A prompt fix **closes** the loss | **FALSE** (declared) | the field's safety net is the write gate; the owner correction *"how much we remember is a storage question"* | treat prompt work as reducing the rate; the gate as the durable fix | **NEW** |

## Raw Notes

Append-only ledger. Entries are timestamped and source-tagged.

- **2026-12-01 · code · `tortoise/extractor_v2.py`** — S1 composed-prompt render measured: `S1_TMPL` 2,699 chars, `_granularity_text` 4,132 chars; `{memory_granularity}` at 16.0 %, `OPERATIONAL KNOWLEDGE` at 37.1 %, `De-emphasize process` at 57.6 % — **these three are percentages OF `S1_TMPL` (2,699 chars), not of the rendered prompt**; the rendered-prompt figures are in §"Position matters" (75.1 % / 83.2 %) — and **the prohibition begins 552 chars after `OPERATIONAL KNOWLEDGE`** (offsets 5106 → 5658), which is invariant even though the pack offsets are not. Command in `docs/evidence/14936/s1-composed-prompt.md`.
- **2026-12-01 · code · `tortoise/extractor_v2.py`** — `_granularity_text()` does **not** contain the prohibition; it injects pack prose + `STATE_VALUE_CARVE_OUT` + `SHORT_SESSION_FACT_RULE` + `_pack_hints_text`. The prohibition is a literal in `S1_TMPL`. A second, narrower token list lives in `S2_TMPL` with a strip-don't-drop clause; the class-level S2/S4 filter is `ANTI_ROUTINE_EXCLUSION`, whose header records that S1 deliberately does not get it.
- **2026-12-01 · code · `packs/*/manifest.yaml`** — all seven packs declare `ontology.memory_granularity`. Five declare a durable operating-model fragment (`dev` delivery-flow shape; `venture` action-item ownership; `portfolio` "by whom"; `product-strategy` delivery chain; `agent-ops` rule + reasoning). Four declare coordination steps as **Ephemeral logistics** (`product-strategy` meeting, `pm` assignment, `agent-ops` approval, `venture` meeting), with `marketing` adjacent (*"scheduling logistics"*).
- **2026-12-01 · code · `tortoise/batch_ingest.py`** — the production per-file indexer *"spends no model tokens — it embeds and files"*; *"wiring extraction DOES need a second change"* (`#14431` P3). A2b therefore FALSE at this head.
- **2026-12-01 · code · `tortoise/extractor_v2.py`** — `_SOURCE_TRANSCRIPT_CAP = 8000`; 9 of 50 measured documents carry a SOURCE TRANSCRIPT block; median document ≈5,211 tokens, all 100 doc rows `turns: 1`. `_S1_MAX_TOKENS = 1500`; cold arm 34/50 (68 %) take exactly two S1 calls; warm 32/50 (64 %) take **more than one** (`{1:18, 2:31, 4:1}`).
- **2026-12-01 · web (rung 2, `sonar`, 5 queries + 7 free fetches) · `arxiv.org/abs/2502.15851`** — *Control Illusion*: system/user prompt separation does not establish a reliable instruction hierarchy; models show inherent bias toward constraint **types** regardless of priority designation. [VERIFIED]
- **2026-12-01 · web · `arxiv.org/abs/2511.14342`** — ConInstruct: models detect conflicting constraints (best avg F1 91.5 %) but *"rarely explicitly notify users"*. Its recency claim (*"the later a constraint appears in an instruction, the more likely it is to be followed"*) **IS in the full text** — the analysis preceding §6 — and is used as supporting evidence above; an earlier revision of this entry recorded the opposite after reading only the abstract, and that was the over-correction this brief's review log documents. [VERIFIED — full text]
- **2026-12-01 · web · `arxiv.org/abs/2102.09690` + `arxiv.org/abs/2307.03172`** — example order/format dominates and swings accuracy near-chance→near-SOTA; middle-of-context is the worst-used position. [VERIFIED]
- **2026-12-01 · web · `direct.mit.edu/coli/article/50/3/1053`** — models *"can heavily rely on few-shot demonstrations, sometimes disregarding detailed task definitions"*. [VERIFIED — snippet; full text 403]
- **2026-12-01 · web · `arxiv.org/abs/2604.01707` + mem0 docs** — the survey names filtering of outdated/redundant/low-utility memories as one of five core management operations (**§5 full text; not in the abstract**); mem0 reconciles with ADD/UPDATE/DELETE/NOOP and separately carries priority scoring and contextual tagging (**mem0's vocabulary, not the survey's**). No system found that ships per-domain in-prompt policy (an **absence**). [VERIFIED abstract / DOCS-STATED]
- **2026-12-01 · web · `arxiv.org/abs/2511.12635`** — cost-asymmetric evaluation: plain metrics disagree with cost-weighted ones in 55 % of reanalysed studies; the Accuracy-best model loses 63.3 % of relevant items; none of five "workload saving" papers priced FN cost. [VERIFIED]
- **2026-12-01 · web · Process Mining Manifesto + Fraunhofer object-centric-from-text** — the operating-model vocabulary (control flow, roles, resources, decision rules; hand-offs). [VERIFIED]
- **2026-12-01 · graph · held points** — `pt_c7e8dd24abff…` (compact render emits granularity only for `dev:`/`product-strategy:` triggers); `pt_ecadf779ef77…` (owner correction: *"how much we remember is a storage question, not an extraction question"*). [INTERNAL]
- **2026-12-01 · issue · `#14936`** — body records scope *"per source class"*; at that date it had **zero comments**, so the per-pack axis and the loss statement were relayed, not recorded. **They have since been relayed onto the issue** — 2026-12-01 (`7328560624`) and 2026-12-02 (`7334491349`), then the DECISION RELAY of 2026-12-07 (`7484407697`, corrected by `7484525921`) — so they are recorded now, and the per-pack axis is a relayed **decision**, not an open question.

## §6 — Questions declared OPEN, not answered

1. **Which route the eval executes against.** Half of this is a finite enumeration and is answered here:
   `extract_session_v2` has exactly **two** production call sites — `tortoise/sdk.py` `_commit_session_v2`
   (the **capture path**) and `sdk.py` `_extract_session_v2` — plus the batch runner the Align stage ruled
   out, because `_batch_item_runner` → `_index_process_unit(llm_model=None)` **embeds and files without
   extracting** (`#14431` P3). **So a document reaches extraction only via the capture path today**, and the
   genuinely open half is Scope's: whether the eval runs on the capture path or waits for a wired
   document route.
2. **What the model actually does with the negative space.** Everything in the Executive summary is the
   prompt *as composed*. Whether the model treats coordination steps as droppable is unmeasured, and the
   literature explicitly refuses to predict it (constraint-type bias; silent resolution). **Only the eval
   can answer this.**
3. **How much of the loss is capacity** (`_S1_MAX_TOKENS = 1500`, 68 % of documents taking two S1 calls)
   rather than instruction. No truncation warning exists in `measurements.jsonl`, so this **cannot** be
   settled from the data on disk — it needs a run.

---

## Review — convergence cycle (fresh context), 7 findings, all dispositioned

**The P0 is a correction in the opposite direction from the one the previous cycle made, and it is the more
interesting failure.** Cycle 1 had recorded that ConInstruct *"does not contain"* the claim that a constraint
appearing later is more likely to be followed, and instructed future lanes not to cite it. **The claim is in
the full text** (arXiv:2511.14342v2, the analysis preceding §6); cycle 1 had verified only the abstract, and
its own `[VERIFIED abstract]` marker said so. **An over-correction that suppresses real evidence is as wrong
as an over-claim, and it is harder to catch because it reads as rigour.** The claim is restored with its
verbatim wording, as supporting evidence for this epic's own recency argument.

**Two P1s were the same failure in different clothes — a citation that was never resolvable:**

1. **The `example distribution` quotation did not exist in its cited source.** It came from a *search
   snippet* of Zhang et al., *Large Language Model Instruction Following: A Survey* (Computational
   Linguistics 50(3):1053–1095, 2024); the paper's actual sentence is *"the LMs prefer to exploit the more
   superficial aspects of the demonstrations rather than the other complex contents"*. Replaced with the
   verbatim sentence, title, venue and year — the substance survived, the quotation did not.
2. **The S1 render offsets were mis-diagnosed, then mis-corrected.** The evidence file's one-command render
   now prints, on a given checkout, `INCIDENTAL process logistics 3505 / 51.6 %`,
   `Apply these per domain 4562 / 67.1 %`, `OPERATIONAL KNOWLEDGE 5106 / 75.1 %`,
   `De-emphasize process 5658 / 83.2 %`, with the totals (2,699 / 4,132 / 6,811) — **all invariant**. The
   two **pack** offsets are not: `build_master_list()` renders packs in an unsorted, readdir-dependent glob
   order (`tortoise/value_extractor.py:341`), so `approval logistics` / `meeting logistics` move per
   checkout (measured 2026-12-07 at `9f15e84a74`: `931 / 13.7 %` and `672 / 9.9 %` here; `574 / 8.4 %` and
   `2056 / 30.2 %` under an alphabetical glob). **Two earlier revisions each mistook a glob order for a
   fixed point** — the first called the mismatch a capture artefact, the second concluded the render was
   stable across commits. No directional claim changes: the prohibition is still LAST at 83.2 %, the
   permission 8 points earlier, and the pack block still sits in the first third — **the "8.4–15.6 %" band
   is withdrawn**, because a span between two order-dependent points is not reproducible.

**`#14415` was cited four times as the tracker for remaining work and it is MERGED.** The open tracker for
the same claim is **`#14431`** — *"a batch-ingested document is never extracted"*. The content claim itself
was true on `main`; a reader following the pointer landed on a merged PR.

**Two P2s:** Assumption 1's source cell pointed at an S1-evidence section that does not exist (the finding
is Align's assumption row 2 — *three stage-level contracts*, not an S1-only claim); and the Raw Notes
percentages (16 / 37 / 58 %) are **of `S1_TMPL`**, not of the rendered prompt, which made them look like
they contradicted the body's 75.1 / 83.2 %. Both labelled. The header's *"two open questions"* is **three**
(§6). No finding required a change of conclusion.

## Review — post-hoc cycle at the PR's final head (fresh context), 5 findings, all fixed

**The P1 is the same class as the S1 offset row above — a number inherited without being re-derived.**

1. **P1 — the S1 render's pack offsets are glob-order dependent, so the "8.4–15.6 %" band was not
   reproducible** (the full account is in the S1 evidence file and in the offset row above). This brief
   carried the band twice: in §"Position matters" and in assumption 3. Both now say what is true — the pack
   block sits in the first third, and its two offsets move with the pack glob order — while the invariant
   anchors it leans on are unchanged (permission 75.1 %, prohibition LAST at 83.2 %, an 8-point margin).
   Assumption 3's validation cell no longer says *"do not rely on recency favouring a block at 16 %"*;
   it says *"a block that early"*.
2. **P2 — the header promised a disposition of cycle 1's 12 findings that this brief does not contain.** It
   said both cycle 1's 12 and the convergence cycle's 7 were *"dispositioned (see the section at the end)"*;
   that section tabulates only the seven. The header now says exactly that: the seven are tabulated, the
   twelve were fixed in place and are **not** tabulated here.
3. **P2 — *"`#14936` has zero comments"* in Raw Notes** was true at its 2026-12-01 date and false at the
   reviewed head; the entry now states both, and records that the relay was posted.
4. **P2 — the Align input was described as `NO ISSUES FOUND`**, which the Align document does not record:
   its Appendix logs a review cycle per round, every one returning findings. The input line now says what
   Align logs, without restating a total.
5. **P2 — this very section's description of the offset correction** (*"four of six … did not reproduce"*,
   *"a capture artefact"*) named a cause that the re-measurement in finding 1 refutes. Rewritten; the
   withdrawn claim is named as withdrawn rather than left standing in the log.

**No conclusion of this brief changes.** Findings 2–5 are provenance and staleness; finding 1 withdraws a
number and keeps every directional claim the epic rests on.

## Review — second post-hoc cycle at the PR's head (fresh context), 2 findings, both fixed

1. **P1 — the Raw Notes ledger still carried the retraction this brief's body reverses.** The
   `2511.14342` entry read *"⛔ A snippet claiming 'later constraints win' is **not in the paper**;
   discarded"* while §"Position matters" restores the claim as supporting evidence and the review log above
   explains that the retraction was the error. **A ledger that contradicts its own body is worse than either
   version alone**, because a lane skimming Raw Notes takes the ⛔ as the current instruction. The entry now
   states the claim is in the full text, quotes it, and records that the earlier opposite reading came from
   an abstract-only check.
2. **P2 — the Align input line's cycle count** (*"five review cycles … the last a P3"*) was invalidated by
   the previous cycle's own edit, which added a sixth to Align's Appendix whose finding is a P2. The count is
   **removed rather than incremented** — the Appendix is the record, and a total restated here re-stales on
   the next append.

**No conclusion changes.** The recency evidence stands as restored; the epic's argument does not depend on
how many cycles Align's own document logged.

## Review — third post-hoc cycle at the PR's head (fresh context), 1 finding, fixed

**P2 — a citation that resolves to the wrong date.** The `#14936` Raw Notes entry credited the relay to
comment `7484407697` *at 2026-12-01*; that comment is the **2026-12-07** DECISION RELAY, and the actual
2026-12-01 relay is `7328560624` (with `7334491349` the next day, and `7484525921` the correction to the
07 Dec relay). A lane chasing a "2026-12-01" comment would land on nothing. The entry now names all four
with their real dates and states the conclusion they support: the per-pack axis and the loss statement are
**recorded on the issue**, not merely relayed.

## Review — fourth post-hoc cycle at the PR's head (fresh context), 1 clarification

The cycle found no new defect in this brief and verified its citations (`#14936`'s four comment ids at their
real dates, the `OVERRIDES:` marker, the ladder recount, the S1 render, the code citations, markdownlint).
It flagged one figure as **unre-derivable**: *"(553 chars after the durable slot)"* named no origin. Replaced
with a derivation a reader can re-run and that is invariant: **the prohibition begins 552 chars after
`OPERATIONAL KNOWLEDGE`** (offsets 5106 → 5658). An unexplained number is not evidence, however close to
right it is.
