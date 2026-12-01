# `#14910` stages 3 + 4 — the type-dispatched connection, and the admission test

**Head measured:** `7f3ed7bd8c2c` (+ the wiring/tests commit that follows it on
`feat/14910-integration-12`) · **Branch:** `feat/14910-integration-12` (PR
**#14912**) · **Tiers:** `#14911` / PR **#14913** — the tier TEXTS below are
quoted from that corpus, never paraphrased, because a rewritten tier would be a
different measurement.

Nothing here writes to `live-v5` and nothing here needs a graph: both stages are
pure planners over the capture's own `embed_list`, which is exactly what makes
them measurable per tier without a model call. The end-to-end wiring is measured
in `tests/test_14910_pipeline_stages34.py` against a private store.

## 1. What was measured before (the eval's own numbers — not re-derived here)

`#14911`'s run (`PR #14913`, report §"What it does not do") on this branch's
predecessor (`3b6177c83faf`, stages 1+2 only):

| tier | before |
|---|---|
| `T-easy` (`hasPart`, both endpoints in one sentence) | **found** |
| `T-cross-sentence` / `T-cross-paragraph` | edge stored with the arrow **backwards** (`salience decay → Tortoise`): directional recall **0.000**, orientation-agnostic 1.000 |
| `T-cross-document` | product id reused, feature **never linked** |
| `T-portfolio-reuse` | **0/1 on both pack profiles** |
| `T-same-name-different-parent` | held by RENAMING the entity (`Alpha's passwordless magic-link login`), not by resolving |
| `T-nand` | NAND **found** as an operator; the **similarity baseline caught nothing at τ = 0.80** |
| `T-mitigation` | lands on the operator on the business pack |
| relation precision | **0.200** (5 planted / 25 written) |
| `T-minutiae` | `minutiae_as_node_rate` **0/0 in the core profile** (vacuous — the profile minted almost no entities) |

So the mechanism was **half** right: NAND and mitigation already landed, and the
thing that was broken was the CONTAINMENT family (found only same-sentence, and
reversed when not) plus reuse, plus the predicates an undeclared write path falls
back to.

## 2. What each stage does

### Stage 3 — five searches, one vocabulary (`tortoise/connection_dispatch.py`)

| family | candidate search | the constraint that does the work |
|---|---|---|
| `part_of` | declared CONTAINER kinds × the batch's own entities, ranked by **document context** (how many of the batch's items mention BOTH ends) | only `(container_kind, part_kind)` rows the packs declare — `containment_declarations()` |
| `declared` | pairs stated together in one item, i.e. the document is the index | `admissible_predicates(from_kind, to_kind)` — **domain/range from the declaration** |
| `mitigation` | the capture's own operators, identified by their ENDPOINT PAIR | the attacking text must name at least one endpoint's topic |
| `impl` | same subject + similarity | an **entailment check**, never the similarity number |
| `nand` | one **question scope** (assertions sharing a subject) | **NLI triage** over (entailment, contradiction, neutral) |

Three details are the actual fixes and each is a recorded decision:

1. **Orientation comes from the DECLARATION, not the word order.** `partOf`
   (`venture: program partOf investment`) writes the PART first, `contains`
   writes the CONTAINER first, and `relation_pair_verdict`'s `REVERSED_PAIR` is
   honoured by swapping the ends. That is the reversed-arrow defect closed at its
   source: the mechanism that produced `salience decay → Tortoise` had no notion
   of which end the declaration puts first.
2. **A reuse statement outranks a tie.** *"Both Alpha and Beta use the same
   audit-log module … consumed by both"* binds ONE module to TWO parents
   (`band_reuse`). Without this arm the tier ties and holds — the inverse of the
   over-merge guard, and the measured 0/1.
3. **One containment spelling per declared kind pair.** `product-strategy`
   declares `product ⊃ feature` TWICE (a `relations[]` row `contains` and an
   `hierarchies[]` entry `Product → Feature` / `hasPart`). Offering both gave one
   parent two candidates, tied the ranking and held a single-parent case — the
   cross-sentence tier held with two identical parents until this was fixed.

### Stage 4 — the admission test (`tortoise/admission.py`)

A mention becomes a node **only** if it types into a kind the active core/pack
declares. The boundary is spelled, because the boundary is the gate:

* declared = the active packs' `objectKinds`/`pointKinds`/`eventKinds`/
  `documentKinds`/`actionKinds`/`kindDefs` **+** core's canonical concept sets,
  in both spellings the classifier emits;
* **not** a layer label (`Object`, `Subject`, `Point`, `Event`, `Source`,
  `Document`, `Action`) — a table is not a kind, so a mention typed only as
  `Object` **has not been typed**;
* **not** a NIL bucket (``""``, `other`, `unknown`, `none`) — `other` is the
  documented NIL bucket, the one answer that must never read as a typing.

Everything else is kept as **evidence**: `{name, kind, verdict, quote, source,
supports}` — the quote from the item's own `quote`/content, the source from the
capture, and `supports` naming which of the batch's claims mention it. **Nothing
is discarded.**

⛔ **It abstains rather than deleting.** If the declarations cannot be read, or if
not ONE entity in the batch carries a declared concept kind, the premise is
absent (indistinguishable from an unreadable vocabulary) — every entity is kept,
`applied: False` is recorded with the reason, and the capture lands as it would
have.

## 3. Measured after — the tiers, per case

Every row is a test in this branch (the file is named), and every case runs the
tier's own text.

| tier | after | test |
|---|---|---|
| `T-easy` | `Tortoise —contains→ memory re-injection`, `band` rung, no model call | `test_the_declared_parent_is_found_with_the_right_arrow[T-easy]` |
| `T-cross-sentence` | **`Tortoise → salience decay`** (correct arrow, directional), parents identified with **0 shared items** — i.e. from document context, not adjacency | `…[T-cross-sentence]`, `test_cross_sentence_is_not_solved_by_similarity_alone` |
| `T-cross-paragraph` | same, correct arrow | `…[T-cross-paragraph]` |
| `T-portfolio-reuse` | **one** module entity, **two** edges (`Alpha → audit-log`, `Beta → audit-log`), `band_reuse` | `test_portfolio_reuse_is_one_entity_with_two_edges` |
| `T-same-name-different-parent` | two edges to two entities, **zero cross edges** | `test_same_name_different_parent_stays_two_edges` |
| `T-nand` | `contradiction` at the **scope** rung; cosine **0.4056 < τ 0.80**, so the baseline **misses** the pair the mechanism catches | `test_the_reversal_is_caught_and_the_cosine_baseline_is_not` |
| `T-nand` hard negative (restatement) | `neutral`, **no NAND operator** | `test_a_restatement_is_not_a_contradiction` |
| `T-mitigation` | `MITIGATES` on the operator's **endpoint pair**, strength **0.3** (evidence band) / **0.5** when the inference itself is attacked | `TestMitigation` |
| `T-minutiae` | **0 of the tier's nine non-entity strings became nodes**; each is an evidence record with quote + source + supports | `test_minutiae_become_evidence_and_never_nodes` |
| a pair with no declared relation | **no edge, no `related` fallback** | `test_a_pair_with_no_declared_relation_gets_no_edge` |

### The cosine baseline, reported rather than assumed

`triage_pairs` computes token cosine on every pair it triages and reports
`cosine`, `baseline_tau` (0.80) and `baseline_would_flag` beside its own verdict;
the stats carry `baseline_flags` and `baseline_misses`. On `T-nand`:
`baseline_misses: 1` — the contradiction is exactly the pair a similarity
threshold does not flag. ⛔ The baseline's number is read by **nothing** in the
verdict path; that is the point of keeping it.

## 4. JEV: where the ladder escalates, and why nothing was called here

Every decision carries `band` and `rung`:

| rung | when |
|---|---|
| `band` | one candidate, one strictly-leading candidate, or exactly one admissible predicate — the easy majority, no model call |
| `jev` | the ambiguous band, through `s2_decision_seam.classify_tail` via `batch_normalise.closed_choice` (3 rounds, 2-of-3 agreement) |
| `escalated` | no self-consistent JEV answer → the caller's LLM rung |
| `held` | nothing answered — **reported, never guessed** |

⛔ **No model was called in this measurement, and that is recorded rather than
hidden.** `TYPESAFE_API_KEY` / `JEV_API_KEY` do not resolve on this box (the same
absence `#14911`'s report records), so the `jev` rung is exercised through a
**stub decider** in the tests (`StubDecider` implements the seam's own
`(items) -> (assignments, stats)` contract, so the closed choice is driven by the
same callable shape JEV provides). What that proves: the offered sets are closed
and the rung is wired. What it does **not** prove: JEV's accuracy on these
decisions — that stays `UNMEASURED` here, exactly as `#14911` reports it, and the
per-decision reliability row remains the eval's to fill once a credential
resolves.

## 5. ⛔ No free-text predicate — the grep

Every emitted relation predicate is a key of `relation_guards.declared_relation_pairs()`
(the packs' own vocabulary); every emitted operator is `IMPL` / `NAND` /
`MITIGATES`, which are ONTOLOGY §2's mechanism words and not predicates at all.

```text
$ grep -n '"related"' tortoise/connection_dispatch.py tortoise/admission.py
(no rows)                       # ⛔ the collapse word is not spellable here at all

$ grep -n 'canonical_predicate(' tortoise/connection_dispatch.py
424:            spelling = canonical_predicate(verdict.predicate, declared) \
428:            spelling = canonical_predicate(verdict.predicate, declared) \

$ grep -nE '"predicate": ' tortoise/connection_dispatch.py
426:            out.append({"predicate": spelling, "orientation": "forward"})
430:            out.append({"predicate": spelling, "orientation": "reversed"})
593:        row = {"src": self.src, "dst": self.dst, "predicate": self.predicate}
601:            "predicate": self.predicate, "band": self.band, "rung": self.rung,
652:                "predicate": decl.predicate,
```

Every one of those sites reads a value that came from
`relation_guards.declared_relation_pairs()`: `spelling` is
`canonical_predicate(...)`'s answer, and `decl.predicate` is a
`ContainmentDeclaration` field built by `containment_declarations()` from the
packs' own rows. There is no branch that spells one.

and, as an assertion rather than a grep, over every tier's batch:

```text
tests/test_14910_connection_dispatch.py::TestTheInvariants::
  test_no_emitted_predicate_is_outside_the_declared_set
```

The pipeline is `declared set → admissible_predicates(from_kind, to_kind) →
canonical_predicate(...)`, so the spelling that reaches the graph is the one the
pack declared. `related` cannot come out of this module because nothing in it
names a predicate that was not read from the declarations.

## 6. Cost

Both stages are pure functions: **zero model calls, zero tokens, zero dollars** on
the measured path. The only model rung is `jev`, which is unarmed on this box (see
§4) and is bounded by the seam's own `BATCH_MAX`/`TIMEOUT`.

## 7. What this does NOT do (named, not hidden)

0. **⛔ The CAPTURE path is BAND-ONLY by default, and the `escalated` rung has no
   caller at all.** `extract_session_v2` passes no `decider` unless
   `TORTOISE_S3_DISPATCH_JEV=1` (which constructs the seam's decider — OFF by
   default, because it is a network call per ambiguous decision and no JEV
   credential resolves on this box), and it passes **no `escalate`** in any
   configuration: the LLM rung is reachable only by a caller that supplies one
   (the tests do, through a stub). So on a live capture an ambiguous decision is
   `jev` when the flag is armed and a credential resolves, and `held` otherwise —
   reported, never guessed. The records name the rung that answered, so
   "band-only" is readable from the capture rather than inferred from this
   paragraph, and wiring `escalate` to the extractor's own LLM rung (as
   `resolve_entities` phase 2 does for identity) is named work, not done here.
1. **The `jev` rung is unmeasured** (no credential) — the stub proves wiring, not
   accuracy. `#14911`'s reliability row stays open.
1a. **Demoted mentions are not journalled.** The evidence record (quote, source,
   what it supports) rides the capture receipt; nothing writes it to the graph, so
   a caller that drops the response drops the mention. Journalling demotions as
   Events is a write-path addition, not a change to the rule.
2. **Store operators are not yet mitigation candidates** — the dispatch's
   mitigation search reads the CAPTURE's own operators, not the graph's, so a
   mitigation of an inference captured in an EARLIER session is out of scope
   here. The `target_edge` shape it emits is the one `commit_ops` already
   resolves across captures, so the writer can land it as soon as a candidate is
   offered; offering one needs a store read this stage does not do.
3. **Cross-document linking** stays stage 1's (`reuse-existing-id`); the
   `T-cross-document` tier's remaining failure is stage 1's store binding, not
   stage 3's candidate generation, and this branch does not claim it.
4. **The dense cosine baseline** is UNMEASURED (`torch` /
   `sentence-transformers` absent) — the reported baseline is token cosine, the
   harder one to beat, and it is named as such in the record.

## 8. The review round, and what it changed

A fresh-context reviewer was dispatched against this diff (per the repo's review
protocol). Twelve findings came back; each was **verified against the primary
source before being applied**, and all twelve were real. They are recorded here
because six of them changed behaviour rather than wording:

| # | what was wrong | what changed |
|---|---|---|
| P1 | the reuse arm fired on a single cue word, so *"Alpha rotated the audit-log key once in March"* wrote **`Beta ⊃ audit-log`** — a composition the document never states | the arm now requires the reuse statement to NAME a second candidate container (measured: `once` alone is no longer enough) |
| P1 | an unreadable PACK catalog silently narrowed the universe to core-only, so `applied: True` and every pack-typed mention was demoted `not_declared` — the receipt blamed the extractor for a read that failed | `declared_kind_universe` returns a `KindUniverse` carrying `packs_read`; the test abstains on `False` and says why |
| P1 | the closed-choice item id did not identify the question: `impl:{i}->{i+1}` named (0,1) for both (0,1) and (0,2), and `nli:{i}-{j}` restarted per section, so ONE answer was applied to a question never asked | ids are the real indices and section-qualified (`impl:0->2`, `nli:events:0-points:1`), with a test that counts six distinct ids where the colliding form produced fewer |
| P2 | `both` and `same` — two of the ten reuse cues — are stopwords, so the cue match could never see them | the cue match runs on a raw-token view (`_raw_tokens`) |
| P2 | the NAND stage ran outside the per-family guards, so a mistyped `about_entities` discarded the four families' already-computed connections | guarded like every family; `batch_entities` also tolerates the `#11333` scalar mistype |
| P2 | `already` was a declared refutation cue, and with "the answers differ" as the only other condition it wrote a NAND between two consistent statements | removed from the set, with the reason recorded beside it |
| P2 | the mitigation exclusion compared an operator endpoint to an ENTITY NAME — disjoint ref spaces, so the arm was dead | compares against the item's own content, the space the operator's endpoints live in |
| P2 | `admissible_predicates`' docstring named a `semantics` field it never emits; `question_scope`'s docstring described an intersection rule the code does not implement | both corrected, and `question_scope` now states the exact-set rule AND the recall cost of it |
| P2 | "Never raises" was false for the NAND stage; "nothing is discarded" was wider than the measurement (the evidence record is not journalled) | fixed / narrowed to what is true, with the journal gap named as residual 1a |
| P2 | `test_the_batch_is_never_lost_to_a_dispatch_failure` passed a non-list `entities`, which returns BEFORE any family runs — it could not fail for the behaviour it named | it now monkeypatches a family to raise and asserts the warning names it |
| P2 | the capture armed neither `decider` nor `escalate`, so two of the four rungs were unreachable and the docstring said otherwise | `TORTOISE_S3_DISPATCH_JEV=1` arms the seam's decider; the default (band-only) is disclosed in §7.0 |

Verified-and-cleared (not re-litigated): the MITIGATES `target_edge` shape is what
`extractor_v2` accepts and re-emits as `target`; a MITIGATES whose target is a
NAND cannot mint an IMPL twin; D3 rewrites the dispatch's relation names before
`plan_relation_edges` resolves them; every containment row plans to a writable
edge; and the wiring order (normalise → admit → dispatch → D3 → S5) matches the
code.

## 9. The second review round: ONE index space for points and events

The next reviewer round found a defect the first round had not reported, and it
is the same *class* the question-id fix in §8 addressed in a different place:

**`batch_entities` numbered `points` and `events` in two index spaces.** Both
sections restarted `enumerate` at `0`, and the two sets were merged into one
`set[int]` on `rec["items"]`, so the integer `0` meant "point 0" AND "event 0".
Three consumers read that intersection as *document context*:

| consumer | what a collision fabricated |
|---|---|
| `part_of_candidates`' `shared_items` | a shared batch item between a part and a container that share none — the evidence the band ranks on, so the band BOUND a parent the document never identified |
| `_dispatch_part_of`'s reuse arm (`shared_items & reuse_items`) | a "stated as shared" the document never stated, so `band_reuse` bound EVERY candidate |
| `_dispatch_declared`'s "both named in one batch item" gate | a declared relation between two entities no sentence puts together; with one admissible predicate it bound at `band`, no model call and no `held` |

Fix: `_batch_items` is now the module's single numbering (points first, then
events, `events` starting at `len(points)`), and `batch_entities`, the reuse cue
set and `_item_at` all go through it — one convention, not three. `_reuse_item_text`
already assumed this numbering, so it is now consistent with its producers.

Non-vacuity: four new rows in `tests/test_14910_connection_dispatch.py`
(`TestTheItemIndexSpaceIsBatchGlobal`) — one per consumer plus the primitive —
all four FAIL on the pre-fix module and pass after (measured).

One more item from the same round:

* `decide_existing_id`'s fall-through HELD record left `rung` at `band`, so a
  held cluster read as band-decided against this branch's own "every rung is
  named on the record". It now says `rung: "held"` (asserted in
  `test_disagreeing_choice_never_invents_a_merge`).

⛔ Not fixed here, on purpose: the E4 union guard
(`tests/test_extractor_v4_s4_stage_claims.py`) also red on this head, because
stage 3/4 REBOUND the merged list as `{**complete_list, ...}`. The guard is
right — a rebinding is the shape that has silently dropped the union before —
so the repair is on the PRODUCTION side and landed in `6906cc2291` (the KEY is
assigned instead, behind a `dict(complete_list)` copy-on-write seam, so the
merged list itself stays the object `result["embed_list"]` reads). Widening the
checker to accept a spread would have weakened a working guard to accommodate
code that did not need to be written that way; this round did not do it.
