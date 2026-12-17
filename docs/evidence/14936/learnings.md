---
title: "What we learned measuring extraction granularity and kind selection (#14936)"
type: evidence
domain: platform
doc_status: draft
created: 2026-12-08
ownedBy: epistemic-team
aboutObjects: "#14936, S1_TMPL, KindClassifier, kind ontology, granularity-ladder"
aboutSubjects: tortoise-extractor
governingAgreement: "#14936"
---

# What we learned — #14936 experiments

**Findings date:** 2026-12-08. **Method:** fourteen tools, 30+ model runs, one document's 45 hand-classified rows
unless stated. **Purpose:** keep the learnings, not the experiment run-log. Failed experiments are named only where they
killed a hypothesis worth not re-testing.

---

## 1. THE HEADLINE: the kind problem is not classification, it is what reaches the classifier

| what was classified | kind matches | gated (A/B) |
|---|---|---|
| **the source sentence itself** (no extraction) | **20/45 (44 %)** | **15/25 (60 %)** |
| the extractor's **paraphrase** of that sentence | 1/14 (7 %) | — |
| shipping paths (verbose S2, and the two-stage classifier) | 0/11 | 0/11 |

**⇒ The classifier and the 48-kind vocabulary are ~15× better on clean input than on what the pipeline hands them.**
Every "we are bad at kinds" conclusion from earlier in the session was measuring the wrong link in the chain.

**And the ceiling is higher than 60 %.** The owner ruled that in at least 3 of the 25 gated misses **the model was right
and the gold was wrong** (see §5). So the true accuracy is above the reported figure, and the gold — the ladder's
`likely kind` — cannot carry a gate.

---

## 2. THE PROMPT IS NOT THE LEVER (measured, 15 runs)

Seven S1 variants — deleting the drop rule, a word swap, a keep-bias, a completeness floor, a pointer-only strip, a
positive-kinds list, and a full rewrite of the reject rule — over the same document and gold:

| variant | A/B lost evidence | committed artifact |
|---|---|---|
| baseline, cap 1500 — FIVE runs of the same prompt | **0.08** (run 5) / **0.16, 0.16** (runs 2, 3) / **0.20** (run 1) / **0.24** (run 4) | ⛔ only 0.08 (`baseline.json`) — the other four's provenance is issue comment **7515904551** |
| baseline at cap 3000 (`baseline@cap3000.json`) | **0.16** — a different CAP ARM, not a repeat | ✅ |
| every other committed variant | 0.08 – 0.28 | ✅ |
| **the rewrite of the reject rule** | **0.52** — worse than every baseline run | ⛔ none — provenance is issue comment **7515253218**, which also holds its "3,272 vs 8,413 chars" (and is where run 4's 0.24 BEFORE-row comes from) |

⛔ **Read the coverage column before quoting a number.** Only the files in `runs/` are re-derivable here: **four of the five**
baseline runs and the rewrite arm are not. `runs/README.md` lists the same gap from the artifacts' side.

**Learnings:**

1. **The baseline alone swings 3× on an unchanged prompt** (0.08 → 0.24; only the 0.08 end is committed). A single-run
   A/B is worthless here; every future comparison needs **≥3 repeats and a median** (or per-item pairing).
2. **No reworded keep/discard rule beats the baseline.** The rewrite was the only variant outside the noise band, and it
   was **worse** — it added a longer, louder drop list, and the model compressed 61 % harder (3,272 vs 8,413 chars).
3. **Deleting the drop instruction entirely does not help** (0.24, inside noise). So the drop rule is *not* what costs us
   the missing 16–24 %. The hypothesis "a prominent drop instruction suppresses retention" is **refuted**.
4. **Raising the output cap does not help** (`_S1_MAX_TOKENS` 1500 → 3000 moved nothing), so the cap is not binding on
   this document.

---

## 3. THE STITCH STEP IS NOT A LOSS CHANNEL EITHER (measured, zero model calls)

`compile_stories` drops any sentence with ≥0.85 token overlap against an earlier one, keeping the earliest articulation.
Applied with the **shipped functions** to three real documents:

| document | dedup-eligible sentences | dropped |
|---|---|---|
| agent-coordination-layer-plan | 380 | **1 (0.3 %)** |
| state-lifecycle-and-pipelines | 246 | **1 (0.4 %)** |
| STORAGE-ARCHITECTURE | 1,541 | **5 (0.3 %)** |

**⇒ It cannot explain a 16–24 % loss.** But the failure mode is real and rare: one of the five dropped a **specific**
sentence carrying a **different number** against a **generic** restatement, at overlap **1.000** — a rule's value lost to a
paraphrase of the same rule. That constant is a granularity-affecting value and is undocumented as one.

---

## 4. THE MENU DECIDES THE KIND — six arms, same points, same model

| arm | menu | kind matches | gated |
|---|---|---|---|
| core-only names (menu size **1**) | 1 | 1/17 | 0/11 |
| narrow: 4 relevant namespaces | 4 | 1/17 | 0/11 |
| all kinds, **names only** | 48 | 7/17 | 5/11 |
| **all kinds WITH descriptions** | 48 | **9/17** | **6/11** |
| `statement` framed as fallback | 48 | 9/17 | 6/11 |
| `statement` removed entirely | 47 | **0/17** | 0/11 |

**Learnings:**

1. **The menu is decisive** — 1/17 → 9/17 with everything else held fixed. Not a model-capability gap.
2. **Descriptions are worth +2 rows** (7 → 9). They are also exactly what the shipping tail omits.
3. ⛔ **"Thin the menu" is refuted.** Four kinds score like one kind. Fewer candidates is not better; it is the worst arm.
4. ⛔ **"`statement` is the villain" is refuted.** Removing it gives 0/17 — the collapse moves to `architectureDoc`. The
   generic does not need deleting; the specific kinds need to be **visible and defined**.
5. ⚠️ **WHAT THIS EXPERIMENT'S MENU IS NOT.** All 48-kind arms offer the PACK kinds to POINT items — a menu the
   classifier's own section rule forbids (`compile_kind_index_spec` excludes pack pointKinds and keeps `points` =
   `{statement}`; `TYPE_SECTIONS` then restricts a point item to that section). The arms were run with their own
   hand-built menu, so the numbers are valid for what they measured — the MODEL's choice from a wide, defined menu —
   but they are **not** the menu the shipped classifier can offer a point, and it never was: with `widen_tail` the
   widened menu is filtered by the item's own section (`allow = self._restrict(item.get("type"))` in
   `KindClassifier.classify_items`, `tortoise/kind_classifier.py`) and the point section is `statement` (+ the
   equally point-restricted shortlist). So `1/17 → 9/17` must NOT be read as a product delta the widening delivers. The
   decomposition says the same: `no_statement` = 0/17 and `statement`-as-fallback = 9/17, i.e. every one of the 9
   matches is `statement`. What survives, and is worth keeping, is finding 2 (descriptions are worth +2 rows) and
   finding 4 (`statement` must stay on the menu) — for the kinds/sections that can legitimately be offered it.

---

## 5. WHAT THE TAXONOMY IS DOING WRONG (structural, and mostly free to fix)

**5.1 A hypernym is offered as a peer.** The only core point kind is `statement` = *"a durable belief, claim, or
proposition — the extraction write kind"*. **Every extracted item satisfies that by definition**, so one of 48 options is
*always* correct while the other 47 are *sometimes* correct. Offering a superordinate class in the chooser *is* the
ambiguity. Framing it "FALLBACK ONLY" did not help.

**5.2 A document kind is in the point-kind chooser.** `dev:architectureDoc` is declared as a **`documentKind`** — a
*document*, i.e. a **Source** — yet it appears in the same list the classifier picks a *point* kind from. And it exists
alongside `product-strategy:architecture` (*"the design and structural decisions for how a solution is built"*), whose own
description calls itself *"the architecture artifact kind"*. A Source kind and a claim kind competing is not a judgement
call the model should ever be asked to make.

**5.3 The same concept twice, with *different* descriptions.** `dev:issue` = *"a tracked unit of work (≡ pm:issue)"* vs
`pm:issue` = *"a tracked work item (GitHub Issue, Linear issue, Asana task) — ≡ dev:issue"*. Each declares the other
equivalent while describing it differently. **Ruling (owner): cross-pack duplication is intentional and stays; harmonise
the descriptions so they can be declared synonyms.** Measured: removing one changed nothing (20/45 both) — so this is
hygiene, not the accuracy problem.

**5.4 Near-duplicate descriptions (≥0.55), each needing one ruling — merge+synonym, or disambiguate:**

| similarity | pair |
|---|---|
| **0.64** | `venture:actionItemCompleted` / `venture:conditionMet` — both *"a dated … Event"* |
| **0.61** | `dev:bug` / `dev:incident` |
| 0.60 | `venture:actionItemCompleted` / `venture:disbursement` |
| 0.58 | `marketing:campaign` / `marketing:channel` |
| 0.58 | `product-strategy:useCase` / `product-strategy:userJourney` |

**Owner's principle:** mild ambiguity between similarly-used kinds is acceptable. So `campaign`/`channel` and
`useCase`/`userJourney` may need nothing; `actionItemCompleted`/`conditionMet` at 0.64 are described almost identically
and must be merged or disambiguated.

**5.5 `bug` is not a subtype of `incident`, and cannot be made one.** All three problem kinds carry an explicit
`(problem family)` marker and are written as **siblings**. And `subclassOf` maps a pack kind to a **core entity type**
(Project, WorkItem, Document, Subject, Object, Action, Event, Point, Source) — **never kind → parent kind**. Kind-to-kind
subsumption is **inexpressible today** (a schema change, priced nowhere yet).

**5.6 The proposed merge rule, from the owner, is description-based:** **if the two descriptions are the same → merge;
if they differ → keep them separate**, even when the names match. In this case harmonise `dev:issue`/`pm:issue` so they
merge.

**5.7 At least 3 of the 25 gated "misses" are GOLD ERRORS** (owner rulings): *"Routing is rule-based rather than
LLM-based, chosen for determinism…"* is the **outcome** of a decision, not a decision (an event of choosing); and *"The
Coordinator never spawns an agent; it posts a Slack message…"* is architecture, not a rule. **The model was right both
times.**

---

## 6. THE 38,590-CHARACTER PROMPT, AUDITED

> **Snapshot provenance:** this audit describes the prompt as it rendered **before** #15642 (three new relations, the
> `qualifier` field, `core:outcome`) and **before** #14964 (document kinds out of the claim menu). The figures below are
>
> those of that render and are left unchanged. ⛔ The prompt has been edited again since (#14936's graded mitigation
> ladder, then the #15642 relation-narrowing sentence), so any "current render" figure is a moving target and is
> deliberately **not** restated here — re-measure before quoting one. What did not move with those edits is the SHAPE of
> the finding, and the kind count in the render (**45** pack kinds, not 47).
>
> Every structural finding below (kind/entity lists ≈36 % of the prompt, big prose rule blocks ≈35 %) is a finding about
> the *shape*, and the shape did not change.

| what | chars | share |
|---|---|---|
| kind/entity list entries (106 lines) | 13,888 | **36 %** |
| big prose rule blocks (31 lines > 200 chars) | 13,459 | **35 %** |
| JSON contract + template + small rules | ~10,850 | 28 % |

The bloat is **not** the kind menu. It is value-handling prose: `CLAUSE-LEVEL STRIP` (1,178 chars), `VALUE FIDELITY`
(737), `OPERATIONAL-VALUE CARVE-OUT` (658), `KIND VALUE FIELDS` (639), `ANTI-ROUTINE EXCLUSION` (638). **One call is doing
kind selection + value fidelity + carve-outs + strip rules.**

**And the shape of the failure is monotone across three data points:**

| call | what else shares it | kind match |
|---|---|---|
| isolated classification, full descriptions | nothing | **9/17** |
| the real classify tail (after 3 fixes) | adjudication framing + "choose from candidate list" | **1/14** |
| the S2 extraction prompt | 38 k chars of extraction + values + contract | **0/11** |

**⇒ You cannot buy kind accuracy by improving the menu while the call stays multi-purpose.**

---

## 7. INSTRUMENT DEFECTS — the ones that produced wrong numbers

Recorded because each cost a cycle, and none was caught by re-reading my own result:

1. **Namespace mismatch.** Compared gold `core:statement` against emitted `statement` → reported 0 matches where 1 was
   correct. **Any kind comparison must be namespace-insensitive.**
2. **An over-trusted gold column.** The ladder's sixth column is **`likely kind`** — one person's estimate, not verified.
   Four kind measurements were taken before its own header was read.
3. **`len(dict)` read as an entry count** → "8 entries" reported where the array had 10, contradicting the same document.
4. **The deepest one: classifying the paraphrase against a kind assigned to the source sentence.** That is an instrument
   mismatch — the classifier is marked for a loss it did not cause. Fixed by the oracle (§1), which is why §1 changed
   everything.
5. **Single-run over-reading.** "The reword doubled the loss" was true; "the baseline is 52 %" was not — that number was
   my own regression, and I nearly published it as the status quo.

---

## 8. UNRESOLVED / NOT ESTABLISHED

- **Whether structured per-chunk extraction beats the narrative.** The raw arm is **blocked**: `chunk_transcript` counts
  **EDUs**, and a document ingested as one user turn is **one EDU**, so it does not split a document at all (an
  81,145-char piece went to S2 and its output truncated at 32k tokens). With length-bounded pieces it then hit
  **HTTP 402 Payment Required** from the fallback provider. **A blocker, not a result.**
- **Connectivity.** 4–7 operators per ~32 points (~12–21 %). Nothing tested moves it. The end goal — connected entities
  per the pack's business logic — is measured at essentially zero connectivity, and no experiment yet addresses it.
- **Kind-to-parent-kind subsumption.** Wanted; schema does not support it; **cost not established.**
- **A larger, second-labelled gold.** 45 rows with 25 gated cannot separate *taxonomy ambiguity* from *model error*, and
  `likely kind` is an estimate. This is now the limiting instrument.

---

## 9. THE METHOD THAT WORKED

What actually produced knowledge, in order of value:

1. **Build the instrument, then measure** — the S1-survival tool killed a change before it shipped.
2. **An oracle arm** — remove one stage and see what the rest can do. This is what turned "we are bad at kinds" into "the
   extractor starves the classifier".
3. **Change exactly one thing and hold the input fixed** — the six-arm menu experiment is the most informative run of the
   session, and it cost six adjudication calls because the points were produced once.
4. **Repeat before believing** — the baseline's 3× swing was discovered by re-running an unchanged prompt, and it
   invalidated every single-run comparison including two of mine.
5. **Ask what the comparison actually compares** — every grader defect was found this way, never by re-reading a result.

---

## Applied: document kinds out of the claim chooser

**Ruling implemented (owner, on #14936 — see §5.2):** `dev:architectureDoc` is a **DOCUMENT kind**. Document kinds label
whole documents (Sources). They must not be offered as options when labelling a single remembered item (a Point/claim).
A Source label and a claim label in the same chooser is a category error the model cannot resolve.

**What was wrong, precisely.** The distinction already existed in the registry (`pack_registry.KIND_FIELDS`,
`CANONICAL_DOCUMENT_KINDS`, `PackManifest.document_kinds` — `pack_registry.py:2112`). It stopped at the registry.
`compile_value_brief` flattened every kind into ONE `{kind: {description, nearMisses}}` map, so
`_build_master_from_brief` had no axis to read and folded every non-core, non-reserved key into `pack_kinds` — the section
the S2 prompt renders as "PACK KINDS (from the pack manifests)" and the classifier's tail menu reads. Of the catalog's
12 declared document kinds, **2 carry a `kindDef` and so reached the chooser** (`dev:architectureDoc`, `dev:runbook`);
the other 10 never reach `pack_kinds` at all and only live in the write gate.

**The seam: carry the axis on the brief, route it in the master.** No new tag was invented — `pack_registry.KIND_FIELDS`
owns the axis; the change only carries its answer across the seam that `#1026`/`#4894`/`#9733` already established
("the compiled brief is the only seam through which a pack's domain reaches the extractor").

- `value_extractor.compile_value_brief` — new **reserved** section `pack_document_kinds`: the sorted namespaced kinds an
  installed pack declares on `ontology.documentKinds` **and** that the brief carries (a kind declared on BOTH
  `objectKinds` and `documentKinds` is not document-only and keeps the old behaviour). Both the catalog and the tenant
  overlay loops contribute; both keep the `#2714` graph gate. Added to `RESERVED_BRIEF_KEYS` (so `_object_kind_vocab`
  never reads it as an objectKind) and to `pack_manifest_store.validate_manifest`'s reserved-namespace tuple (a tenant
  namespace may not shadow a brief section — the `#4894` pin asserts the two lists agree).
- `extractor_v2._build_master_from_brief` — those kinds are **popped out of `pack_kinds`** into a new
  `master["document_kinds"]` section (description preserved; `pack_values` still gets the declaration, so nothing is lost
  to the value machinery). Popped AFTER the brief loop, not skipped inside it, exactly so a document kind that declares
  value fields keeps its declaration.
- `extractor_v2.master_kind_forms` — reads `document_kinds` too, so the **S5 minted-kind write gate is unchanged in
  width**: the kinds moved section, they did not leave the closed vocabulary. `_object_kind_forms` (the entity write
  gate) is untouched, and `create_source(documentKind=…)` never consults the master at all — a document ingest still
  names its own genre.

**What this buys, for free, because everything reads the same bucket:** the verbose render, the compact render, the
core-only namespace list, and the classifier's widened tail menu (the `#14936` lane's `widen_tail`/`descriptions` arms,
which build their menu from `master["pack_kinds"]`) all lose the document kinds from the chooser in one change. **No
prompt section is rendered for them**: the extraction pipeline has no document/Source output leg, so there is nothing to
render them for.

**The test** — `tests/test_14936_document_kinds_not_in_claim_menu.py::test_a_document_kind_is_not_offered_as_a_claim_label`.
It asserts on the chooser and the write gate, never on which section a master carries (the section is the implementation):
the master's `pack_kinds`, the rendered PACK KINDS block of the verbose **and** compact S2 prompt, with an ordinary object
kind asserted present as the control; then that every declared document kind — including the 10 kindDefs-less ones — is
still admitted by `master_kind_forms` / `_object_kind_forms`. Run against `HEAD` (detached `git archive` copy of the tree,
same test file) it **fails** with `dev:architectureDoc` and `dev:runbook` in `pack_kinds`; on this change it passes.

**Two calibration tests needed a repair, neither a shape re-pin:**
`tests/test_pack_manifest_store_extraction.py::TestTenantMaster::test_default_master_pack_kinds_byte_identity` recomputed
the expected keyset with its own oracle; it now also models the new routing rule (read from the **registry**, not from the
code under test). `tests/test_pack_brief_hints_4894.py::test_a_pack_may_not_be_named_after_a_reserved_section` iterates
`RESERVED_BRIEF_KEYS`, which is what forced the reserved-namespace tuple above — the pin did its job.

**Left alone, deliberately:** the kind index (`compile_kind_index_spec`) still maps document kinds into its `objects`
section, so the classifier can still assign one to an *entity* it is restricting to entity kinds. The ruling names the
claim chooser, the index's per-type restriction already kept the POINT lane free of them, and narrowing the entity lane is
a separate product question (the `#14936` lane's `widen_tail` arm is **no longer** the place to argue it: since #15666's
P1-B it filters its widened menu by the same `_restrict(item["type"])` the retrieval uses, so it no longer crosses the
per-type boundary. ⚠️ `runs/kind-arm-fixed.json` therefore measures the PRE-fix crossing menu, not the shipping one).

---

## Applied: the mitigation modulator

**Ruling implemented (owner, on #14936, 2026-12-09):** a mitigation is a **signed modulator** of an
operator's *relevance*, baseline **exactly 1.0**, going down *or* up — superseding the `#2315`
graded-dampener band `[0.10, 0.50]` and its *">0.50 would invert the claim — use NAND"* clause. A
mitigation still never refutes and never contradicts (that is NAND's); it moves how much a
connection **bears** on the matter, which is its own axis because two claims can both be true and
still be irrelevant to each other.

**Where the numbers live.** `tortoise/weights.py`'s module docstring is still the single source.
`MITIGATION_MODULATOR_LADDER` declares the geometric ladder (`decrease` ×0.80/0.625/0.50/0.10;
`increase` ×1.25/1.60/2.00), and `increase × decisive` has **no key at all** — the absence is the
ruling, and `mitigation_multiplier` raises rather than answering, so no formula can hand the
strongest possible *down*-shift to a caller who asked for *up*. `MITIGATION_MODULATOR_MIN/MAX` are
derived FROM the ladder table, so the weight clamp and the ladder cannot disagree.

**Two derivations that had to be argued, not copied.**

1. **ε is an EXPONENT.** `m = M^ε` with `ε = clamp(2 × confidence, 0, 1)`. EP's neutral confidence is
   **0.5**, not 1.0, so a raw reading would have *halved every un-argued mitigation*. As an exponent,
   ε = 0 is exactly neutral for every cell (`M ** 0 == 1`); as a product (`σ·M·ε`) it would mean
   "totally irrelevant", the opposite end. Capped at 1.0: evidence restores a declared effect, it
   never amplifies beyond it.
2. **The clamp order was the blocking defect, and it was not a style question.**
   `NAND_BASE_WEIGHT (8.0) × 2.0 (operator target) = 16.0` already exceeds the `10.0` structural
   ceiling. With the modulator inside the structural product, `increase × strong` evaluated
   `16 × 2.0 = 32 → 10` and `decrease × moderate` evaluated `16 × 0.625 = 10.0 → 10` — **both silent
   no-ops**, the parameter accepted and changing nothing. The fix is two ceilings: the structural
   derivation is clamped to `[0.1, 10.0]` as before, the modulator is applied **after** it, and the
   result is re-clamped to the **band-expanded** ceiling `[0.01, 20.0]`. An operator with *no* live
   mitigation still never exceeds 10.0, so the contradiction ceiling is untouched; only the
   modulator's own declared band widens it.

**Stacking v1 = `max |ln m|`, in a named function, not an accident of a `max()` call.** Multiplying
would let a ×2.00 and a ×0.50 cancel to exactly neutral — two mitigations silently producing "no
mitigation". On an exact `|ln m|` tie the **down** side governs (doubt beats enthusiasm), so the
operator's weight cannot depend on the graph's row order.

**Elicitation.** `tortoise_mitigate_operator` and the `mitigate` arm of `tortoise_adjust_relationship`
now take two closed `choice`s with the multiplier bracketed in the description, defaulting
`decrease`/`moderate`; the free numeric `strength` is **gone from the CONTAINER** — the one door the
onboarding document taught, `tortoise_adjust_relationship`.
⚠️ SOFTENED IN SHAPE ONLY, NEVER IN DIRECTION: an existing caller passing `strength=` to the
container got a `TypeError`, so it accepts the number again as a DEPRECATED alias that RESOLVES to
the closed pair — `charge='decrease'`, magnitude from `legacy_strength_grade` (graded on the
clamped amount, band edges s ≤ 0.293 / 0.441, so `decisive` is unreachable, exactly as in the
migration) — and never forwards it.
⛔ THE POSITIVE ARM DOES NOT BOOST. The first cut of the alias read the SIGN (`s >= 0 → increase`),
which turned every value a pre-#14936 caller could actually have sent ([0.10, 0.50], a
NON-NEGATIVE dampening amount under `w_eff = w x (1 - strength)`) into the opposite write: a 0.5
meaning "halve it" became ×2.00, silently, on the one door the shim exists for. The rule at
`weights.py`'s `legacy_strength_grade` is the one the alias now obeys — a legacy number can only
have meant "less relevant", so the charge is always `decrease` and a boost is a NEW declaration
(`charge='increase'`). A negative `strength` was never legal pre-#14936 and is refused with the
closed pair named. The RULING above stands — the closed pair is still what the door and the
onboarding teach, the alias is marked deprecated in the served description an agent reads, and it
cannot buy a boost, so it is not the free number #14936 removed.  The number still answers,
UNCHANGED, on the retired
`tortoise_mitigate_operator` (which always kept its own `strength` arm), on the retired
`tortoise_operator_action` shim, and on
`SDK._mitigate_operator`, because `INGEST_CONTRACT` §3.2 key 6 declares a numeric `strength` — and a
declared pair also stores the **derived down-only projection** as `mitigation_strength`, so those
strength-only readers keep a truthful answer (a boost projects onto the weakest dampening, never a
strong one).

**Migration.** `legacy_strength_grade` is the one mapping (`s ≤ 0.293 ⇒ slight`, `≤ 0.441 ⇒
moderate`, else `strong`; thresholds = the geometric midpoints of adjacent steps on the old strength
scale; **never `decisive`**, because the old band capped at exactly ×0.50).
`tools/migrate_mitigation_ladder.py` applies `legacy_mitigation_props`, which keeps the raw number as
`legacy_strength` and leaves `mitigation_strength` in place — that is what makes the migration
idempotent across a `rebuild_all`.

**Two replay gaps found by driving it, not by reading it.** The declared pair is a new Point
property, and the `#5048` class bit twice:

- the graph fold (`projection._revise_point`) had no clause for the `PointRevised` extras, so a
  **re-declared** modulator reverted on rebuild — measured `2.0 → 0.8`, a boost coming back as a
  `slight` dampening. Caught by
  `test_5048_mitigated_by_replay.py::TestDeclaredModulatorSurvivesRebuild::test_a_RE_mitigation_declaration_replays`.
- the pure fold (`projection._apply_one`, `check_consistency`'s reference view) needed the same
  clause, and both props are declared in `projection.entities._POINT_DECLARED_PROPS` so a rebuild does
  not log a false "not declared" drift warning for them.

**Tests** — `tests/test_14936_mitigation_modulator.py` (52 cases; hermetic ladder/ε/migration/refusal
tests plus two live end-to-end writes):

- a boost is **observable** for every `op_type` × operator-target combination with `annotation_factor`
  **pinned at neutral**, and `decrease × moderate` (the other no-op) is asserted as an exact ratio —
  `5.0`, not merely "different from 10.0";
- a doubted premise pulls **toward 1.0 from both sides**, refutation is **exactly** neutral, and
  `ln(decrease) == −ln(increase)` for every symmetric grade;
- ε: 0.5 → full effect, 0.0 → exactly neutral, ≥0.5 **capped**, unreadable → neutral (never 0);
- `increase × decisive` refused at the SDK door **before any graph access**, an unknown grade refused,
  and a *stored* hole resolving to the strongest valid **up**-step, never a down-shift;
- migration: the documented mapping, never `decisive`, the raw value preserved, and a migrated row
  pricing **identically** to the un-migrated one.

**Repairs this forced, each a real second copy of a superseded rule:**
`tests/test_6151_annotation_band.py`'s two mitigation assertions (they pinned the *clamp absorption*
the fix removes — a `strong` mitigation on a 16.0 base now lands on **5.0**, not 8.0/10.0);
`tests/test_onboarding_variants.py`'s `never >0.50` pin (superseded by decision — it now pins the
ladder and refuses the old *arithmetic*, which is what a copier would get wrong);
`tests/test_11609_write_containers.py`'s four container cases; `tests/test_3815_…` and
`tests/test_5048_…` expectations (mechanically to `mitigation_factor_for_strength`, since the
strength→effect mapping IS the migration rule). `tests/test_weights_mitigation.py` was **deleted**: its
subject was the `1 - strength` formula, which no longer exists, and its surviving read-path coverage
moved into the issue-numbered file rather than being kept as a second, finer-grained home.

**⚠️ One gate this lane could NOT clear, deliberately.** `tools/surface-guard.py` reds: changing
`tortoise_adjust_relationship`'s served declaration **is** an MCP-surface change (the inputSchema is
derived from the signature), and the tool reserves `surface_manifest.py cut` to a human ("once, by a
human") with the approval recorded in `docs/product/canonical-mcp-tools.md`. Re-cutting the baseline
here would have dropped the approval requirement silently, which is exactly what that gate exists to
prevent.

**⚠️ Left alone, deliberately.** `tortoise/extractor_v2.py`'s MITIGATES prompt still asks for a
numeric `strength` in `[0.10, 0.50]`. That still works (it reads as the `decrease` ladder); it simply
cannot express a boost, and changing an extraction prompt is its own measured change — and that file
carries a sibling lane's uncommitted work in this worktree. The upstream-pinned served skill
`how-to-use-tortoise` (a mirror of `tortoise-skills-and-integrations`) still states the old band: it
cannot be edited here without breaking its sha256 pin, so it needs the upstream edit plus
`tools/served_skills_parity.py --sync`.

## Applied: relation vocabulary + outcome

**Issue #15642, owner ruling 2026-12-09.** The graph held what was decided and why, and almost
nothing about **who does what for whom** — measured on a real business document, **4 operators for
33 points (~12 % connectivity)** (`runs/om-probe/narrative.json`), because `dependsOn` had to carry
both provision (*"I do this for you"*) and use (*"I read your data"*) and can distinguish neither.
⚠️ **TWO probe runs exist and BOTH are now committed** (`runs/README.md` names the difference): the
second, `runs/narrative.json`, prices the same structure at **7 operators for 31 points (~23 %)**. The
ruling cites the 4/33 run because that is the observation it was taken on; quoting only that one would
have been a single-run figure with no artifact, and swapping it for 7/31 would have dropped the
observation behind the decision. Both are minority connectivity — that conclusion holds either way —
but the honest record is the pair, not a choice between them.

### What changed

- **Three relations join the closed vocabulary** (`pack_registry.SEMANTICS_VALUES`, 13 → 16):
  `realises` (concrete thing → the capability/requirement it embodies), `serves` (active → active:
  provider → consumer), `access` (active → passive, **with a required qualifier**). All three are
  **structural** — no row in `SEMANTICS_MECHANISMS` — so they are plain edges, not belief carriers,
  which is the same reason `related`/`transacts`/`ownedBy`/`managedBy` have none.
- **`dependsOn` narrowed to PREREQUISITE** — *the target must exist, or must have happened, for this
  to work* — declared in `SEMANTICS_DESCRIPTIONS` (a one-line genus-differentia gloss per value,
  pinned equal to `SEMANTICS_VALUES`) AND **rendered into the S2/S4 output contract**, which is the
  channel where a meaning is actually CHOSEN (`extractor_v2._relation_narrowing_sentence`, which reads
  the words out of that map rather than retyping them; `docs/ONTOLOGY.md` §8 is the long-form ruling).
  ⚠️ **And the #15737 review RETRACTED a claim this section briefly carried.** An earlier cut said the
  map "had exactly one consumer in the tree — a test", so the narrowing "reached nothing that selects a
  relation". Measured against this PR's base (`main @ c4e5371a8e`), that is FALSE: `OUTPUT_CONTRACT`
  has ended with `_relation_narrowing_sentence()` since #15666, and the core-only variants derive from
  it, so every render already carried the gloss. The narrowing was wired into the choosing channel
  already — pinned on base by `test_the_narrowing_rides_the_prompt_on_every_variant` — so this PR
  changes nothing about it; what was missing was the RECORD of it here, which is all this section now
  adds. Whether the wording moves the measure is NOT claimed (prompt wording is not the lever — §2).
- **A bare `access` is REFUSED by every generic door.** `link_entities` / `tortoise_create_edge` carry
  no qualifier parameter and the structural mint has no property slot (§9.6), so they refuse `access`
  outright (`pack_registry.bare_edge_refusal`); the qualified write is the relation RECORD, whose
  writer reaches the private mint (`TortoiseSDK._create_edge`). Pack declarations are validated at
  load by the same `validate_relation_qualifier`. ⚠️ **Corrected by review (P1-C): the first cut
  added `access` to the generic predicate set and its own round-trip test asserted an UNQUALIFIED
  `access` edge LANDED** — the write the module docstring says must not happen.
- **Direction pinned, inverse spelling forbidden.** `serves` records **provider → consumer**
  (`SEMANTICS_DIRECTIONS["serves"] == "->"`, `RELATION_DIRECTION_RULES`), and
  `relation_write.plan_relation_edges` **refuses a stated `dependsOn` that is the inverse of a stated
  `serves` over the same pair** — one fact, one edge, order-independent.
- **`outcome` is a core Object kind** (the REALISED end state), on every surface that mirrors §5:
  `CANONICAL_OBJECT_KINDS`, ONTOLOGY §5 + §6's Object row, `extractor_v2.CORE_OBJECT_KEYS`,
  `extractor._OBJECT_KIND_VOCAB` (the legacy 14-kind subset), `value_extractor`'s core descriptions,
  and `tools/probe_extractor.UNDESCRIBED_CORE_KINDS`.
- **`access`'s qualifier is a second, CLOSED axis** — `RELATION_QUALIFIER_VALUES` =
  `read`/`write`/`read-write`, `RELATION_QUALIFIER_REQUIRED` = `{access}`, one validator
  (`validate_relation_qualifier`) consumed by BOTH the extractor channel and the write leg. Missing /
  blank / unknown / wrong-case / wrong-type all **refuse the relation**; a qualifier on a meaning that
  takes none is refused as decoration; the qualifier is part of the record's dedup identity, and a
  second *differing* qualifier over one pair is a **named fold** (`access:write`), never a silent
  duplicate.

### Tests added

`tests/test_15642_operating_model_relations.py` (25 cases) — the three relations resolve and land as
themselves (read back **out of the graph**, per relation, because "accepted" cannot tell a relation
that landed from one re-spelled or reversed); the same three through the record channel
(`_assemble_relations` → `plan_relation_edges`); `access` rejects missing/blank/unknown/wrong-case/
wrong-type and accepts + carries each valid qualifier; `serves` is recorded provider → consumer with
the reverse query asserted **empty**; `dependsOn` writes for a genuine prerequisite, its description
reads as PREREQUISITE, and it is refused as `serves`'s inverse spelling; `outcome` is a declared
Object kind on every mirror of §5, distinct from `goal`/`indicator`/an Event reading, and expands as
a `subclassOf` root.

**Pre-existing pins updated (not weakened), each a copy of a superseded vocabulary:**
`test_mechanism_write_path_9963`'s mechanism-free set, `test_operator_label_vocabulary`'s §8 table,
`test_10999_batch_story_relations`' advertised-verb loop (it must supply `access`'s qualifier — a
bare `access` is *deliberately* refused), `test_relation_write_11237`'s `RelationEdge` field set
(`qualifier`), `test_9079_edge_lane_declared`'s carrier partition, and the manifest/docs lists:
`config/ci-surfaces.yml` (surface + a `durations` row), `docs/EXPANSION_PACKS.md`'s
"the writers accept (…)" list, `packs/_template/manifest.yaml`, and ONTOLOGY §6's Object row.

### The residual this lane could NOT close

**The qualifier rides the RECORD and the RECEIPT, not the graph edge.** `projection/edges.py`'s
structural mint takes no property parameter (§9.6), and the approved surface's one linking verb
(`sdk.link_entities`) honours params only on its direct/operator arms — so stamping `access`'s
qualifier on the edge needs an **SDK surface change**, which is owner-gated (MCP/SDK surface
approval). Concretely: `MATCH (a)-[:access]->(b)` today says *that* a doer uses a thing, not whether
it reads or writes it; two `access` statements differing only in qualifier are one edge with the
second **named** as a fold. The `RelationEdge.qualifier` docstring and `_VALID_EDGE_PREDICATES`'s
comment both state it rather than leaving it to be discovered.

**⚠️ One pre-existing red is NOT this change's.** `tools/ci_selection.py --integrity` names
`test_14936_document_kinds_not_in_claim_menu.py`, `test_14936_mitigation_modulator.py` (untracked
sibling-lane files) and the deleted `tests/test_weights_mitigation.py` entry — all three were in the
worktree's dirty state before this lane started, and they are what reds the six
`tests/test_ci_selection.py` cases that assert `integrity(m) == []`. `tools/surface_manifest.py check`
reds on the same deleted file, for the same reason.

**Line-shift fallout, repaired (and attributed).** Adding lines to
`tortoise/extractor_v2.py` re-stales two hand-typed citation pins that a capstone test
re-derives from the tree: `docs/evidence/7949-capstone/probes/capstone_measure.py`'s
`_IDLE_CITES` (11 cites) and `preregistration.json`'s `extractor_v2.py:12493` →
`:12596`. ⚠️ **Both were already red before this lane**: measured, every `_IDLE_CITES`
cite sat **51 lines** behind the tree from the sibling lane's uncommitted
`extractor_v2.py` edits alone, before this change added its own 52. So the repair is
shared, not attributable to #15642 — but leaving freshly-corrected numbers beside stale
ones would have been worse. `_pass_ran`'s docstring carries the same class of cite
(`:16315-16318`, `:16319`, `:17573-17579`, `:17583-17587`) which **no test asserts and
this lane did NOT guess at** — a +52 shift does not land them on a plausible target, so
hand-mapping them would have been invention.

---

## Re-measurement: 2026-12-16 (n=5) — the goal metric did not move outside noise

**Measured at `d2840308f2` on current `main`, 5 repeats** of `tools/operating_model_probe.py` on the same ladder
(`docs/evidence/14936/granularity-ladder.md`, `--only-doc S1`, 45 rows), the same source
(`product/2026-07-10-agent-coordination-layer-plan.md`), the same arm (`narrative`) and the same threshold (0.45).
All five runs exited 0; none was discarded. Artifacts: `runs/2026-12-16/rep1` … `rep5` (`narrative.json` plus its
wrapper `probe.json`; `runs/README.md` lists each). The provider reported serving `deepseek-flash` when
`deepseek-v4-flash` was requested; no baseline artifact records the model that produced it.

### Baseline (both committed runs of the same arm, 2026-12-10)

| run | points | entities | operators | operators / point |
|---|---|---|---|---|
| `runs/narrative.json` (run A) | 31 | 36 | 7 | 7/31 ≈ **0.226** (22.6 %) |
| `runs/om-probe/narrative.json` (run B) | 33 | 23 | 4 | 4/33 ≈ **0.121** (12.1 %) |

Both are real runs of the same arm; they differ for a cause not established here, and are **not averaged**.

### New spread (2026-12-16, n=5)

| run | points | entities | operators | operators / point | gated matched (25) | gated kind agreement (25) | all matched (45) | all kind agreement (45) |
|---|---|---|---|---|---|---|---|---|
| `rep1` | 12 | 17 | 12 | 1.00 | 10 | 3 | 14 | 3 |
| `rep2` | 6 | 24 | 0 | 0.00 | 6 | 2 | 8 | 3 |
| `rep3` | 26 | 26 | 0 | 0.00 | 6 | 2 | 11 | 3 |
| `rep4` | 13 | 21 | 0 | 0.00 | 4 | 1 | 10 | 2 |
| `rep5` | 10 | 23 | 0 | 0.00 | 5 | 1 | 10 | 2 |
| **spread** | 6–26 (median 12) | 17–26 (median 23) | 0–12 (median 0) | 0.00–1.00 (median 0.00) | 4–10 (median 6) | 1–3 (median 2) | 8–14 (median 10) | 2–3 (median 3) |

**`kind agreement` is agreement with the ladder's `likely kind` column — an estimate, not a correctness label.**

### Did the goal metric move?

**Connectivity (`operators / points`) — no improvement; the movement is inside the noise band.** Per-run values
are **1.00, 0.00, 0.00, 0.00, 0.00** (min 0.00, median 0.00, max 1.00, mean 0.20). Against the baselines 0.226
and 0.121, the median **fell** by 0.226 and 0.121 respectively: 4 of 5 repeats emitted **zero** operators (`rep1`
emitted 12 operators over 12 points; the others 0 over 6 / 26 / 13 / 10 points). Both decreases (0.121 and 0.226)
fall **inside the recorded noise band of 0.08–0.24**, and the new run-to-run spread (0.00–1.00) is much wider than
that band. ⚠️ The 0.08–0.24 band was measured on the S1 overlap metric (§2), not on connectivity — it is the only
recorded noise band, so this compares to that band; a connectivity-specific noise band is still unmeasured.
**Verdict: inside noise; not a demonstrated improvement (the median direction is down).**

**Kind agreement with the `likely kind` column — no comparable baseline; current level is inside noise.** The
per-run counts are gated (of 25): **3, 2, 2, 1, 1** (min 1, median 2, max 3; median 2/25 = 8.0 %) and all (of 45):
**3, 3, 3, 2, 2** (min 2, median 3, max 3; median 3/45 = 6.7 %). ⚠️ The baseline artifacts record `kind_match: 0` in
both runs, but that was the pre-#15960 exact-string comparison against backticked gold cells (which can never equal
an emission); §7 item 1 separately records the namespace mismatch that also forced it to 0. It is **not** a
comparable baseline. Against that 0 the movement is 0.067–0.08 — at or below the band's 0.08 floor — and it is
confounded by the instrument fix, so it cannot be attributed to the ontology fixes.

**Matched-and-linked** (the probe's end-goal number): gated baseline 8/25 (run A) and 11/25 (run B); new gated
10, 1, 3, 4, 0 → min 0, median 3, max 10. All baseline 15/45 and 16/45; new all 14, 3, 8, 5, 2 → min 2, median 5,
max 14. Also down at the median, with the same instrument caveat.

### Confounds between the baseline and this run

Current `main` is not `baseline + the six ontology fixes` only. Between the baseline artifacts' commit
(`0415665f5e`, 2026-12-10) and this run's main (`d2840308f2`, committed 2026-12-15; run 2026-12-16), the tree
also took **#15995** (typed bucket
routing in S2: rules/standards/targets/risks routed to `entities[]`, `points[]` reserved for rationales; landed
2026-12-13), **#16058** (`rule` promoted to `core:rule`), **#16068** (SKOS type schemes), and other extractor
changes. The point count fell from 31/33 to 6–26 (median 12), consistent with typed bucket routing; connectivity
rests on `operators`, which the S2 contract wires between **points** (or points and events), so a smaller point
population can reduce the operator substrate independently of the ontology fixes. This is an observation, not an
established cause — no A/B was run here.

### Follow-up diagnosis on the 2026-12-16 (n=5) runs: entity relations vs dropped Event links

Inspecting the committed `rep1..rep5/narrative.json` payloads shows why `operators / point` read as `0.00` on 4 of 5 runs:

| run | points | entities | events | operators (emitted) | kept entity relations | unbound refs (dropped links) |
|---|---|---|---|---|---|---|
| `rep1` | 12 | 17 | 15 | 12 | **14** | 27 |
| `rep2` | 6 | 24 | 12 | 0 | **23** | 18 |
| `rep3` | 26 | 26 | 11 | 0 | **18** | 34 |
| `rep4` | 13 | 21 | 20 | 0 | **17** | 31 |
| `rep5` | 10 | 23 | 12 | 0 | **20** | 18 |

1. **Connectivity did not vanish — it moved onto entity relations.** Every run emitted **14–23 entity-to-entity relations** (median 18, 100 % kept by `_assemble_relations`). Measuring connectivity via `operators / point` alone misses entity-to-entity structure after #15995 routed rules, targets, and risks out of `points[]` into `entities[]` and `events[]`.
   `emitted_operators` (`_operator_count`) counts operators wired to **points or events**, not Point↔Point only — the payload commits the count, not the endpoint buckets.
2. **Real link loss lives in `unbound_refs` (128 dropped links across 5 runs):**
   - **74 / 128 (58 %):** Events trying to link to entities via `about_entities`, dropped because the topic channel is points-only (`#8653`).
   - **47 / 128 (37 %):** References rejected because the target kind is not a Subject kind — dominant kinds `product-strategy:component` (11), `dev:risk` (10), `core:rule` (9), `core:standard` (7), then `dev:epic` (3), `core:workflow` (3), and single `core:other` / `core:plan` / `dev:bug` / `core:target`.
   - **5 / 128 (4 %):** Subject-kind binder notes (`the binder owns that edge and reads slots, not about_entities`).
   - **2 / 128 (2 %):** `the target is a :Subject node — the object-role lookup is label-scoped to :Object`.
