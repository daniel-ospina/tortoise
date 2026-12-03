# #14911 — the layered synthetic eval set: mechanism conformance, measured

**Head measured:** `96e6fd833a52` (`test/14911-layered-eval`) · **Corpus:** `corpus/corpus.json`,
13 tiers, 17 documents, 1 corpus run under **2 pack profiles** · **Graphs:** one per
(profile, tier), `t14911_<profile>_<tier>` on this lane's own container
(`docker://:@127.0.0.1:16416`, `fdb-lane-285a61b6f6`) — **never `live-v5`, never the shared 6379
instance** · **Model:** `deepseek-v4-flash` (the extraction default; the provider served
`deepseek-flash`, which the product reports as a substitution) · **Cost:** 767,403 prompt +
47,431 completion = **814,834 tokens over 108 calls, `cost_usd` 0.0411**, 324 s of ingest wall
clock.

**Thresholds:** `PREREGISTRATION.md` at `8cded3eb160b`, committed and posted on the issue
(comment 7291642095) **before the first execution**. Nothing in its **§1–§6** was edited after the
run; the disclosures a reader must see are §7 and the dated §8 addendum.

Every write went through `mine_knowledge_from_session`; every read through `graph_overview`,
`search_knowledge`, `get_entity`, `explore_connections` or `list_knowledge` — the SDK doors the MCP
tools map onto. No Cypher was hand-built, no HTTP was hand-rolled, no graph other than a `t14911_`
one was addressed. A question those doors could not answer is a **gap**, recorded in §6, never
worked around.

---

## 1. The answer in one sentence

**The mechanism is much stronger than the real-corpus failures suggested on contradiction and on
mitigation, and much weaker on the thing the issue calls the headline: a pack's declared relation is
found only on the same-sentence tier, and two of the three cross-sentence / cross-paragraph finds are
stored with the arrow BACKWARDS — while with NO pack installed the extractor mints almost no entities
at all and drops the very relation it correctly extracted.**

Three of the four tiers the issue treats as the hard cases (cross-sentence, cross-paragraph,
cross-document) fail their pre-registered bar on the business pack and fail harder on core; the
over-merge guard holds, but by *naming* each feature after its parent rather than by resolving a
shared noun — which is the same behaviour that makes a genuine portfolio reuse impossible, and it
appears in this run as `T-portfolio-reuse` scoring **0/1 on both profiles**.

## 2. The pre-registered verdicts — 43 rows over 13 tiers × 2 pack profiles

`PASS` = the metric cleared the bar fixed in `PREREGISTRATION.md` §3. `UNMEASURED` = the metric
could not be computed; it is never counted as a pass.

| tier | metric | bar | core | product-strategy |
|---|---|---|---|---|
| T-easy | relation recall | ≥ 0.80 | **0.000 FAIL** | **1.000 PASS** |
| T-easy | entity recall | ≥ 0.80 | **0.000 FAIL** | **1.000 PASS** |
| T-cross-sentence | relation recall | ≥ 0.60 | **0.000 FAIL** | **0.000 FAIL** (orientation-agnostic 1.000, **reversed**) |
| T-cross-paragraph | relation recall | ≥ 0.40 | **0.000 FAIL** | **0.000 FAIL** (orientation-agnostic 1.000, **reversed**) |
| T-cross-document | reuse (one product id) | ≥ 0.80 | **0.000 FAIL** | **1.000 PASS** |
| T-cross-document | relation recall | ≥ 0.40 | **0.000 FAIL** | **0.000 FAIL** |
| T-alias | alias-merge accuracy | ≥ 0.80 | **0.000 FAIL** | **0.000 FAIL** |
| T-same-name-different-parent | **over-merge count** | == 0 | **UNMEASURED** (no entities) | **0 PASS** |
| T-portfolio-reuse | one module, two edges | ≥ 0.80 | **0.000 FAIL** | **0.000 FAIL** |
| T-nand | NAND recall | ≥ 0.70 | **1.000 PASS** | **1.000 PASS** |
| T-nand | recall − cosine@0.80 | ≥ +0.20 | **+1.000 PASS** | **+1.000 PASS** |
| T-nand | recall − cosine best-τ | ≥ +0.10 | **+1.000 PASS** | **+1.000 PASS** |
| T-nand | false positives on paraphrases | ≤ 1 | **UNMEASURED** (no resolved, undisputed negative — §7.2/§7.3) | **1 PASS** (one resolved undisputed negative; §9.2) |
| T-mitigation | lands on the operator/claim | ≥ 0.50 | **0.000 FAIL** | **1.000 PASS** |
| T-noop | node-count invariance | ≥ 0.90 | **0.000 FAIL** | **0.000 FAIL** |
| T-enrich | same entities + a source | ≥ 0.80 | **0.000 FAIL** | **0.000 FAIL** |
| T-evidence-ordering | sourced outranks unsourced | ≥ 0.80 | **1.000 PASS** | **0.000 FAIL** |
| T-minutiae | minutiae-as-node rate | ≤ 0.10 | **UNMEASURED** (0 entities) | **UNMEASURED** (0 entities) |
| (all) | relation precision | ≥ 0.60 | **0.200 FAIL** (5 planted / 25 written) | |
| (all) | nand precision (ref 24, added 2026-12-01 — §9) | ≥ 0.90 | **0.609 FAIL** (14 correct of 23 written) | |
| (all) | cost | ≤ $2.00 | **$0.0411 PASS** | |
| (all) | tokens | ≤ 2,000,000 | **814,834 PASS** | |
| (JEV) | entity match / predicate / NLI | ≥ 0.90 each | **UNMEASURED — no credential** | |

Tally over `scores.json.thresholds` (43 rows): **15 PASS, 21 FAIL, 7 UNMEASURED**, broken down as

- **36 per-tier rows** (18 thresholds × 2 profiles): 13 PASS / 19 FAIL / 4 UNMEASURED — the four are
  ref 8 (`T-same-name-different-parent`, core, guard unexercised: no entities), ref 13
  (`T-nand`, **core only**: `nand_false_positives` with no resolved, undisputed negative there, so
  the `<= 1` bar is not a test on that profile) and ref 18 (`T-minutiae`, both profiles, no entities
  to admit);
- **4 global rows**: precision (19) FAIL, **NAND precision (24) FAIL**, cost (23a) PASS,
  tokens (23b) PASS;
- **3 JEV rows** (20–22): all UNMEASURED, emitted explicitly with the reason rather than dropped —
  a pre-registered row that is silently absent is indistinguishable from one removed because it
  failed.

The failing rows concentrate in exactly the layered tiers the issue was built to test.

## 3. The five findings, each with its evidence

### 3.1 With no pack installed, the mechanism writes no entities — and drops the relation it got right

On `T-easy` (core) the extractor **did** extract the relation and then discarded it:

> `"drops": [{"src": "Tortoise", "dst": "memory re-injection", "predicate": "hasPart", "reason":
> "the endpoint 'Tortoise' names no entity this capture wrote — an edge to nothing is not written
> (#11237)"}]`

`graph_overview("taxonomy")` after the run: `Point 8, Object 0, Subject 0, Event 1, Source 1` — the
node layer is empty. Across all 13 tiers the core profile produced **17 Objects and 5 Subjects**
against the business pack's **38 Objects and 6 Subjects**, and in four tiers it produced **none at
all** (`T-easy`, `T-cross-sentence`, `T-cross-paragraph`, `T-minutiae`). `T-nand` is NOT one of
them: it wrote 3 Objects and is therefore excluded from this count, which is the tier-by-tier
taxonomy in `out/tier-core-*.json::taxonomy_final`. ⛔ Corrected on review (#14913 round 2): this
sentence said `Event 0` (the artifact reports `Event 1`) and named `T-nand` among the empty tiers.

This is the issue's "which packs work, which break" answered at the mechanism level: the admission
path for an entity depends on a pack declaring its kind, and the core vocabulary does not declare
`product`/`feature`. The extractor recognises the endpoints and has nowhere to put them. **The
drop is fail-visible** — the receipt names the reason — which is the right failure direction, but it
means a core-only install cannot build a product model at all.

### 3.2 The cross-sentence / cross-paragraph relation is found with the arrow BACKWARDS

`T-cross-sentence` (product-strategy) has both endpoints and exactly one `hasPart` edge between them:

- written: **`salience decay → Tortoise`** (feature → product)
- asserted by the corpus and by the receipt's own `stated_predicate`: **`Tortoise → salience decay`**

The receipt reports `written: 1` and the door reads the same edge back, so this is not a
self-report/reality mismatch — it is the *orientation*. `T-cross-paragraph` reproduces it
(`graph compaction → Tortoise`). The pre-registered directional metric therefore scores 0.000 with
`relation_recall_orientation_agnostic` = 1.000 and `relation_reversed` = 1, which is why both numbers
are in `out/scores.json`: a backwards `hasPart` is a different defect from a missing one, and
collapsing them into one number would have reported "not found" about a relation that is right there.

`T-cross-document` is a third variant: the feature (`hot-region compaction`) is re-created as a
`core:workflow` with no edge to the product at all, and the product id **is** reused (one `Tortoise`,
`reuse_ok` 1.000). So the both-new + reuse case splits: the *entity* reuse works, the *edge* never
lands.

### 3.3 The over-merge guard holds — but by renaming, not by resolving, and that breaks genuine reuse

`T-same-name-different-parent` (product-strategy) PASSES the hard gate: two products, two features,
zero over-merges. The way it passes is the finding:

```text
Beta  --hasPart--> "Beta's SSO-only login"
Alpha --hasPart--> "Alpha's passwordless magic-link login"
```text

Neither feature is called `login`; each is named after its parent. Nothing was disambiguated at
resolution time — the ambiguity never formed. Held from the opposite side, on
`T-portfolio-reuse`, a module genuinely serving **two** products:

```text
entities: the platform team, Beta, Alpha        ← the audit-log module is ABSENT
```text

**One module, two parents is impossible under the same rule that makes two `login`s safe.** The
mechanism that prevents the over-merge is the mechanism that prevents the merge. On the business pack
it scores 0/1; on core 0/1 (core also created no module). The two numbers the issue asked to be
reported separately — alias-merge accuracy and over-merge count — therefore do not trade off here;
they are two ends of one rule, and this run shows the rule's cost.

`T-alias` fails for a related reason: exactly **one** `Acme` entity exists (so nothing multiplied),
but `Acme Corp` is not addressable — `surface_forms_resolved` 1 of 2. The merge happened at
*filing* time and left no second name behind, so a later mention of "Acme Corp" has nothing to bind
to. Reported as `alias_merge_accuracy` 0.000 **and** `alias_surface_form_coverage` 0.500, because
"one entity" and "both spellings work" are different facts.

### 3.4 NAND and mitigation are where the mechanism does what the design says

`T-nand` (both profiles): the NAND is found, read back through the point-expand door as an operator
edge, on the very points the reversal produced —

```text
NAND  "Red was believed to be the right dashboard palette … red reads as urgent"
   ↔  "Red was wrong for an alerting surface … every tile look[s] critical"
```text

and the cosine baseline catches **nothing** at the pre-registered τ = 0.80 (`recall_at_tau` 0.000,
best-τ upper bound also 0.000 with 0 false positives). That is the issue's headline claim, and it
holds — with the caveat in §5 that **N = 1 pair per profile**.

`T-mitigation` (product-strategy): the argument that weakens the claim lands **on the claim**, as a
NAND operator against the point carrying it (`"Slow onboarding causes customer churn…"` ↔ `"The
churn figure covers only the first quarter…"`) — not as a floating point. On core the claim's
endpoints were extracted (`IMPL: slow onboarding → customer churn`) but nothing landed, so it is
0.000 there.

`T-evidence-ordering` splits by profile and the difference is the finding: core ranks the sourced
claim **first** (index 0 vs 3); the business pack ranks the *unconfirmed* red belief **above** the
sourced blue position (index 1 vs 2) — with the evidence note itself at index 0. Ranking the source
note first and the unsourced belief above the sourced claim is not evidence-ordering; it is
closeness to the evidence. Recorded as FAIL with the full ranked list in `out/scores.json` so a
reader can judge the ordering rather than the label.

### 3.5 A restatement still multiplies the claim layer — and a second source adds a new fact

`T-noop` (`Δ` after re-ingesting a byte-identical document in a new session):

| profile | ΔPoint | ΔObject | ΔSubject | ΔEvent | ΔSource |
|---|---|---|---|---|---|
| core | **+2** | **+1** | 0 | +1 | +1 |
| product-strategy | **+4** | **+1** | 0 | +1 | +1 |

The `+1 Source` is expected and not counted as noise. The Point/Object growth is the #14691 T1
failure reproduced at tier granularity: `noop_correct` 0.000 on both profiles, against a
pre-registered bar of 0.90.

⛔ **WHAT THE BAR GATES, stated because §2.4 and §3 row 15 are not the same sentence** (#14913
round 3, P2): §2.4 defines the POPULATION as Point/Subject/Object/Event counts and says `Event` is
not noise, while row 15 fixes the BAR as `ΔPoint == 0 and ΔObject == 0` — so the gate is Point and
Object, exactly as pre-registered, and `ΔSubject` is computed and reported but NOT gated. That is
reachable rather than theoretical: `T-enrich` shows `ΔSubject +2` on both profiles (§3.5 below), and
a run invariant in Point/Object but growing Subjects would still score 1.0. It is disclosed rather
than fixed because changing the check to cover Subject would move a pre-registered bar after the
results were seen — the one thing this report's method forbids; the change belongs in a new
pre-registration.

`T-enrich` fails its second leg in the same direction: the restated fact becomes **3 points on core
and 2 on the business pack** (`fact_points`), and BOTH profiles grew entities — core `ΔObject 0`,
`ΔSubject +2`, the business pack `ΔObject +1`, `ΔSubject +2` — so "the same fact, a new source"
arrives as new entities rather than as an added source. Entity growth and claim duplication are not
separable here: both fail together. ⛔ The `ΔObject` figure is stated PER PROFILE because the two
differ (`out/scores.json` → `scores[T-enrich].enrich.delta`): quoting one profile's `+1` beside the
other profile's point count is how a zero-growth result reads as growth.

## 4. Per-relation-type precision / recall / F1, and the invention axis

Per relation type, over all 26 tier runs (`scores.json` → `relation_prf`):

| family | declared | found | precision | recall | F1 |
|---|---|---|---|---|---|
| `hasPart` | 16 | 3 | **0.800** (4 TP / 1 FP) | **0.188** (3/16) | 0.304 |
| `opposes` | 0 | 0 | — | — | — |
| `supports` | 0 | 0 | — | — | — |

`opposes` and `supports` have **no entity-edge ground truth in this corpus** and their blank cells
are the honest consequence: NAND is an OPERATOR between Points, so it is measured at that level
(§3.4, a 1.000 recall read back through the point-expand door), not as an entity edge. A family with
0 declared relations cannot have a precision or a recall, and a number there would be invented.

⛔ **`declared`/`found` and `TP` ARE DIFFERENT POPULATIONS, which is why TP (4) exceeds `found` (3)**
— stated because the two columns sit on one row and a reader is right to expect TP ⊆ found
(#14913 round 2, P2). `found` counts DECLARED relations resolved in the ground truth; TP counts
WRITTEN edges whose label this family owns and whose endpoints the tier plants, and the planted-pair
set is **orientation-agnostic** (`score_tiers.py` adds each pair in both directions), so a reversed
edge is a TP here. Orientation is not hidden — §2 reports it per tier as `reversed` on the three
cross-* tiers — and the pre-registered definition (row 19, `planted / written`) is applied as fixed
rather than tightened after seeing the numbers.

**Precision per family is EXCLUSIVE about labels.** `IMPL` is a *mechanism* label that both the
`hasPart` and the `supports` families accept, so an edge labelled `IMPL` is credited to **neither**
family's precision and is reported under `unmapped` — the first cut of the scorer credited it to both
and reported `hasPart` precision 0.500 when every `hasPart`-labelled edge was planted. Across all
written edges: 25 written, **5 planted, 20 unplanted → global precision 0.200** (the pre-registered
row 19, which counts every written edge, including labels no family owns).

⛔ **The bar is pre-registered; the metric is not, and row 19 now discloses both.**
`PREREGISTRATION.md` §3 opens with "`precision` = found / written-and-tested, computed over the
relations the receipts wrote whose endpoints resolve to a declared entity". The scorer implements
`planted / written` (`RULE_PRECISION`) — stricter about what earns the credit of a true positive —
so the two quantities are not the same one, and an earlier version of `global_thresholds`' docstring
called them "quoted from PREREGISTRATION.md verbatim". Both are now reported in
`scores.json → thresholds` row 19 (`value` 0.200; `value_preregistered` **0.120** = 3 found / 25
written-and-tested), and **the verdict is FAIL under either reading**, which is why the deviation is
disclosed rather than repaired by re-wording a bar after the run.

Per predicate across all 26 tier runs: `related` 11, `IMPL` 5, `hasPart` 5, `dependsOn` 4. The
`related` bucket is the #14691 T6 collapse at tier granularity — it is never credited to a family,
and its 11 occurrences are why global precision and `hasPart` precision differ so sharply.

⛔ **ALL 20 UNPLANTED EDGES NAME AN ENDPOINT THE TIER'S GROUND TRUTH DOES NOT DECLARE**, so
that is not the discriminating rule and an earlier spelling of this paragraph used it as one (#14913
round 4, P2 — re-measured from `scores.json` → `relation_edges.unplanted_rows`). The axis that
separates them is whether the endpoint's TEXT exists in the tier at all. Of the 20 unplanted
edges, **9 name at least one endpoint that does not occur in that tier's own source text**.

- **11 rows name endpoints the tier's text contains** (e.g. `the nightly job` → `hot-region
  compaction`, `Kimmy` → `12 March design review`, `Tortoise` → `the graph`) — a real phrase
  connected to something the ground truth does not plant;
- **9 rows name an endpoint whose text does not occur in the tier** — the invention axis the issue's
  T5 asked about, and the population in the table below. An earlier cut listed SIX; the count is
  **NINE** — the three `T-nand` rows were missing.

⛔ **NOT ALL NINE ARE INVENTED TOKENS**, and this paragraph has been wrong twice: a first cut
implied all six were invented, and a correction quoted "verbatim" spans whose quotations do not
appear in the text. Re-measured by substring search against `corpus/corpus.json` per tier (#14913
rounds 2–4, P2): two of the nine rows ALSO carry an endpoint the tier does contain (`the launch` in
*"Who is the launch customer …"*, `slow onboarding` in *"so slow onboarding causes …"*), so those
rows qualify on their **other** endpoint — which is why the table names the ABSENT endpoint instead
of calling the edge invented.

The nine rows carry **8 distinct absent strings**, and the degree matters. Five are near-misses of
something the tier contains: two paraphrases (`private deployment in Acme's own region` ← *"a private
deployment in their own region"*; `one-year schema freeze` ← *"the schema frozen for a year"*), two
compounds of a present head (`blue` / `red dashboard palette` ← `dashboard palette`), and one
inflection (`customer churn` ← *"Customers churn because onboarding is slow."*). **Three appear
nowhere in the tier in any form** — `platform teams running agents in production`,
`durable memory across redeploys`, `agent-memory for production agents` — all three in the two
`T-cross-document` rows, and those are the actual invention signal. The extractor also RENARRATES
(§6, G6), so absence from the text is not by itself proof of fabrication.

| tier | profile | predicate | endpoints | absent from the tier's text |
|---|---|---|---|---|
| T-alias | product-strategy | dependsOn | `private deployment in Acme's own region` → `the launch` | `private deployment in Acme's own region` |
| T-alias | product-strategy | dependsOn | `one-year schema freeze` → `the launch` | `one-year schema freeze` |
| T-cross-document | product-strategy | dependsOn | `platform teams running agents in production` → `durable memory across redeploys` | both |
| T-cross-document | product-strategy | hasPart | `agent-memory for production agents` → `durable memory across redeploys` | both |
| T-mitigation | core | IMPL | `slow onboarding` → `customer churn` | `customer churn` |
| T-mitigation | product-strategy | IMPL | `slow onboarding` → `customer churn` | `customer churn` |
| T-nand | core | related | `blue dashboard palette` → `dashboard palette` | `blue dashboard palette` |
| T-nand | core | related | `red dashboard palette` → `dashboard palette` | `red dashboard palette` |
| T-nand | product-strategy | related | `blue dashboard palette` → `the dashboard` | `blue dashboard palette` |

The other **11** carry both endpoints verbatim in the tier's text and are *stated but unplanted*.
**The 0.200 is therefore a floor, not a verdict on invention**: the precision rule is deliberately
conservative (it credits only the tier's planted pair), and the report does not upgrade "absent" to
"invented" anywhere.

## 5. The two baselines, and what they can and cannot support

**Cosine baseline (NAND).** Pre-registered at τ = 0.80 on the product's embedding model. That model
is **not installed on this box** (`EmbeddingModel.get()` → `None`; no `torch`, no
`sentence-transformers`), so the dense variant is **UNMEASURED** and the baseline actually computed
is **token-cosine over content-token counts**, reported under its own name. The deviation makes the
baseline *harder* to beat, not easier — token overlap is higher on a negation pair than a dense
embedding's similarity is — so the result is not a lenient win. Numbers: mechanism **1.000**,
token-cosine@0.80 **0.000**, token-cosine best-τ **0.000**. ⛔ The zero-false-positive reading is
**structural, not a win**: every similarity in this pair set sits below the pre-registered sweep's
first τ of 0.50, so nothing fires at any τ the sweep tests, and at the τ that would catch the
positive (`0.3953`) the higher-valued negative (`0.4677`) fires FIRST — so "0 false positives at
every τ that would catch the pair" is FALSE and is not claimed. What the pair set supports is the
narrower statement measured here: at the pre-registered τ the baseline catches neither the reversal
nor any negative, because it catches nothing at all. **N = 1 declared pair per profile**: the margin is unanimous but the sample is
one, and the report treats it that way — the metric passed its bar, the *evidence* for the design's
NLI claim rests on a single pair until the corpus grows more of them.

**JEV reliability: UNMEASURED, for two independent reasons.**

1. **No credential resolves.** `tortoise.s2_decision_seam._api_key()` was asked **once, by the run**,
   and its full resolution order — `$TYPESAFE_API_KEY` → `$JEV_API_KEY` →
   `~/.pi/agent/jev-config.json` → `<repo>/.env` — yields nothing on this cell. The probe is recorded
   in `out/run-index.json` (`jev_probe`) and read back by the scorer, so `out/scores.json` is a pure
   function of the committed files rather than of the box that re-scores it (a reviewer holding a key
   used to flip this status without any work changing; `tests/test_14911_layered_eval.py` now patches
   every socket shut and requires byte-equality). The instrument reports the list it tried rather than
   substituting another model for the cheap one.
2. **The seam has no primitive for the three decision types.** Its public surface is
   `vet_verdicts` (a `noul` + `score` per candidate) and `classify_tail` (a `choice` over offered
   kinds). None of them answers *"same entity?"*, *"which predicate?"* or *"does this contradict
   that?"*. So even with a key, "per-decision JEV reliability" is not measurable through the seam as
   it stands — **that is itself an answer to the issue's question**, and it is the escalation
   signal: the cascade cannot be judged because the seam does not expose the decisions the cascade
   makes.

What *is* measured, on the same denominators, is the **deterministic decision agreement** — the
product's own decisions against the adjudicated answer:

| decision type | n | agreement | what it means |
|---|---|---|---|
| entity match (merge vs keep-apart) | 3 | **0.333** | both alias cases are losses (§3.3); ONE over-merge case is correctly kept apart. `n` is 3, not 4: the other over-merge case never ran (`ids_a` and `ids_b` both empty, `over_merge_unresolved` 1), and `keep-apart` there is the absence of a test — the same reason row 8 for it is UNMEASURED |
| predicate selection (family correct) | 16 | **0.188** | 3 of 16 — the orientation and missing-edge findings above |
| NLI triage (contradiction vs not) | 8 | **0.625** | 5 of 8. `n` is 8, not 10: two of the ten pairs never resolved (§9.1 resolved one more), and `not flagged` on an unresolved pair is not a `not-contradiction` call. Of the 3 misses, one is the `T-evidence-ordering` direct red↔blue pair on **core only** (`no-call`), and two are the mislabelled `T-nand` paraphrase of §7.2 on **both profiles** (read as a contradiction) |

⛔ None of those three numbers is a JEV reliability figure and none is reported as one. Each
`n` is the **EXERCISED** denominator, and `scores.json → deterministic_decisions.*.declared` keeps
the unexercised rows beside it (`entity_match` declared 4, `nli_triage` declared 10). An
unexercised row is stored with `observed: null` and `correct: null` rather than read as agreement —
the earlier table scored `keep-apart` off `not same_id`, which is False both when two parents
resolved to different ids AND when neither resolved to anything.

## 6. Gaps, and the doors that could not answer

| # | gap | consequence |
|---|---|---|
| G1 | `graph_overview("namespaces")` cannot drive a kind scan (no kind names in the reply) — worked around exactly as #14691 did, via `pack_registry`'s declared kinds | none on the numbers; recorded so the gap is not rediscovered |
| G2 | `explore_connections(include_content=True)` returns `[]` for an **entity** id — it is a point-only door | entity edges are read from `hops=1` walks instead; operators from point expands |
| G3 | the `sources` door reports per-Source POINT COUNTS, not point→Source links | `T-enrich`'s "a source is attached to *this* fact" is measured as "a new Source exists AND the fact is carried by one point" — a proxy, stated |
| G4 | JEV: no credential, and no seam primitive for the three decision types (§5) | rows 20–22 UNMEASURED; the escalation path cannot be judged from this run |
| G5 | the dense embedding model is absent (`torch`/`sentence-transformers` not installed) | baseline is token-cosine (§5), labelled |
| G6 | the extractor RENARRATES: the source's sentence never appears verbatim in a claim point | pair sides are declared as discriminating token sets in the corpus (`a_any`/`b_any`) rather than as phrases — declared ground truth, not a scorer relaxation |
| G7 | research **rung 2 refused**: `web_search` (`sonar`) returns `PERPLEXITY_API_KEY not set`, and rung 1 (`seo-intelligence` MCP) is unavailable | the tier ladder is grounded in this repo's own measured failures and is **not** corroborated against an external benchmark's tier structure — as stated in `PREREGISTRATION.md` §6 |
| G8 | `$AGENT_INFRA_PATH` is unset and the two mandate files named by the dispatch (`~/.pi/agent/state/LANE-BRIEF-PREAMBLE.md`, `TORTOISE-GRAPH-BRIEF.md`) do not exist on this box and are provisioned by nothing (agent-infra#3377 / #1193) | those two readings **could not be performed**; they are not claimed anywhere in this report |

## 7. Disclosures — what changed after the first run, and what did not

**7.1 Two tier graphs were deleted and re-run.** The first smoke pass (one tier, both profiles)
populated `t14911_core_t_easy` and `t14911_product_strategy_t_easy`; the freshness guard then
**correctly refused** the full sweep on those two graphs (`REFUSING TO MEASURE A GRAPH THAT IS NOT
FRESH`). Both were dropped (`redis-cli GRAPH.DELETE` on this lane's own container — harness
housekeeping, not a product read) and re-run. The guard's refusal is itself evidence for
`PREREGISTRATION.md` §4.

**7.2 One paraphrase label was found WRONG after the run, and is reported both ways.** The
`T-nand` hard negative meant to be a restatement resolved to two points that genuinely contradict
(A: *"…red reads as urgent"*, B: *"red was wrong for an alerting surface"*). The pair carries a
`label_defect` record in the corpus with the evidence, and the score keeps **both** counts:
`nand_false_positives` = 1 (committed labels) and `nand_false_positives_label_corrected` = 0. The
verdict (bar ≤ 1) is PASS either way, which is why correcting the label is not used to change a
verdict — only to stop a reader concluding the mechanism mis-flagged a paraphrase.

**7.3 Three scorer defects were fixed after the first score, all in the direction of removing a
manufactured failure or a manufactured pass** — and each is pinned by a test in
`tests/test_14911_layered_eval.py`:

- **statement matching** was substring-based, which paired a claim needle with the raw transcript
  turn and reported "the mitigation never landed" about a landed mitigation (`says`, `a_any`);
- **episodic turn points** (`<doc>_t<N>`, `[assistant] …`) were allowed to satisfy a statement
  needle although they carry no operator;
- **three vacuous passes** were removed: `reuse_ok` on zero entities, `alias_merge` on an
  unaddressable second form, and `minutiae_as_node_rate` = 0/0 on a tier with no entities at all;
- **two more vacuous passes were removed after review** (#14913 round 2), found by dispatching a
  reviewer over the committed artifacts rather than by the first score: `noop_correct` reported
  1.0 when the taxonomy series had fewer than two snapshots (every delta `0` by arithmetic), and
  `nand_false_positives <= 1` PASSed over a tier whose only negatives were one unresolved pair and
  one pair whose label the corpus itself concedes. Both now report **UNMEASURED** with the reason,
  which is why ref 13 moved from PASS to UNMEASURED on both profiles and the tally is 14/20/8.
- provenance edges (`aboutObject`/`aboutSubject`) were excluded from the written-edge population.

**No threshold was changed. No ground-truth expectation was changed except the disclosed label
defect. `PREREGISTRATION.md`'s §1–§6 were reformatted for the repo's markdown lint and nothing else**
— the CI `docs` gate reddens on MD022/MD032, so blank lines were added around headings and lists. The
one substantive addition is the **dated §8 addendum** (row 24 and the role-pair scoring definition),
disclosed in §9 below. A one-line check a reviewer can run, which with whitespace ignored shows that
addendum and nothing else:

```text
git diff --ignore-blank-lines -w 8cded3eb160b -- docs/evidence/14911-layered-eval/PREREGISTRATION.md
```

## 8. What would falsify this report

- Re-running at a later head and finding `T-same-name` over-merges → the guard's mechanism changed.
- Finding `hasPart` stored in the declared direction on `T-cross-sentence` → §3.2's orientation
  finding was a head-specific defect, and the tier now passes.
- A NAND recall below token-cosine on a larger T-nand set → §3.4/§5's unanimous margin was an
  artifact of N = 1.
- `T-noop` reaching ΔPoint = 0 → §3.5 is fixed and this report is stale.

## 9. Instrument addendum — added 2026-12-01, after the run, BEFORE the next scoring run

⛔ **No pre-registered bar was changed and no ground-truth expectation was edited.** Two defects were
found in the INSTRUMENT by an independent audit of the #14922 after runs
(`docs/evidence/14911-nand-audit/`), and this section records what was fixed, why, and what the
bundle re-scores to. `scores.json` in this directory was regenerated from the committed artifacts by
the amended scorer; the artifacts themselves are untouched.

**9.1 A declared token set could never match a stopword — so a hard negative never resolved.**
`T-nand`'s second hard negative is declared as `["red", "not", "ship"]`. `says_tokens` compared a
declared set against `content_tokens`, which DROPS function words — `not` among them — so that
declaration could never match any text, in any run. The pair was therefore permanently
"unresolved", which is one of the two reasons ref 13's negative population was empty. A declared
token set is what a human wrote, so the test is now membership in the text's words.

**9.2 What that moves.** Ref 13 now resolves on the product-strategy profile: `1 PASS` (it was
UNMEASURED on both). The pair it flags is the one §7.2 already records as a declared label defect,
so this PASS is not evidence the mechanism stayed silent — it is evidence that the bar `≤ 1` is too
loose to say anything. That looseness is exactly why the row below was added rather than tightened
(tightening a bar after seeing results is what a pre-registration forbids).

**9.3 Row 24 — NAND precision, over every operator every tier wrote (bar ≥ 0.90).** Ref 13 is a
false-positive bar over `T-nand`'s **two** declared `paraphrase_pairs`; a run that minted fifty
contradicting operators across the rest of the corpus still reported "NAND holds" — the 50 counted
operators of run 1 land on **10 tiers, 8 of them declaring no NAND pair** (9 of 10 in run 2), so the
phrase "the two declaring tiers" describes a corpus, never the spread of this run. Row 24 measures the
quantity that bar was about, over the population that matters: **every NAND operator the run wrote,
in every tier**, scored against a per-tier `expect.nand_ground_truth` declaration that says, for each
pair of statement roles, whether a NAND between them is correct — (a) a stated alternative, (b) two
options of one decision (ONTOLOGY §8 `mutuallyExclusive`), or (c) spurious, with the subtype naming
what it actually is. An operator whose statements do not both resolve to a declared role is
**UNSCORED** and reported (`nand_operators_unscored`) — counted in neither the numerator nor the
denominator, because assuming it correct hides the defect and assuming it spurious manufactures one.

The declaration is the adjudication of all 131 NAND operators the #14922 after runs wrote, recorded
row by row with its reason in `docs/evidence/14911-nand-audit/TABLE.md`; it is written into
`corpus/corpus.json` by `docs/evidence/14911-nand-audit/sync_corpus_ground_truth.py`, whose `--check`
fails if the corpus and that adjudication drift.

**Measured on this bundle:** 23 operators written, 23 scored, **14 correct → precision 0.609, FAIL**
(the bar is 0.90). The same metric re-scored on the #14922 after runs reads **0.286** and **0.231** —
see `docs/evidence/14911-nand-audit/REPORT.md` §3, which is where the over-firing is measured.

**The denominator has a declared floor.** Substring matching over hand-written prose means one
re-worded document can make a whole tier's operators unscored, and the row already refused to grade
**zero** resolved operators. Grading **one** was still possible, and that is the same vacuous pass in
a narrower form. Two rules now bound it:

- **Absolutely, per tier-profile row:** if a row wrote operators and resolved **none** of them, row 24
  is **UNMEASURED** (`fully_unscored` names the rows). A share over the whole corpus is NOT enough on
  its own — a tier holding less than the bound of the population could go 100 % unscored and the row
  would still grade (measured: 20 resolved in one tier + 4 fully unscored in another gives share
  0.1667 and a **PASS at 1.0**, which is why the absolute rule exists), and on this run **5 of 7
  tiers hold under 20 %** of the population. Rows 8 and 13 are absolute for the same reason.
- **Proportionally, over the corpus:** the unscored share of the written operators may not exceed
  **20 %** (`NAND_UNSCORED_SHARE_MAX`), which catches diffuse degradation across many rows.

Row 24 reports `value_unscored_share`, the bound it was held to, `population_ok`, `unscored_by_tier`
(the unscored count summed per tier), `fully_unscored`, and — for the rows that graded nothing at all —
`missing_rows` (a declared `(tier, profile)` that wrote no artifact) and `unmeasured_rows` (one whose
artifact exists but is not `ok`: refused as stale, or crashed before writing). The last two are
disjoint and each makes the row UNMEASURED. This is an admissibility rule, not a bar:
the bar is unchanged at ≥ 0.90, **this run is unaffected** (0 unscored of 23 written), and the rule is
recorded in PREREGISTRATION §8.2 because it is a rule about what the row may grade at all.

**9.4 What did not change.** The 42 original thresholds, their bars, and every ground-truth
expectation. The bundle's tally moved 14/20/8 → 15/21/7 for the two reasons above (ref 13 PASS on one
profile; row 24 added FAIL), and the deterministic NLI-triage denominator moved n=7 → n=8 because the
declared-token fix resolves one more pair — both are measurement changes, recorded here rather than
diffed away.

## 10. Reproduce

```bash
# 1. a private lane container (never 6379, never live-v5)
eval "$(uv run python tools/test_lane.py uri)"
cd docs/evidence/14911-layered-eval

# 2. the run — 13 tiers × 2 pack profiles = 26 tier runs, fresh graph each,
#    ~5.5 min, ~815k tokens
DEEPSEEK_API_KEY=… ./run.sh run_tiers.py

# 3. the score — pure function of out/, no graph, no key, no network
TORTOISE_DB_URI="docker://:@127.0.0.1:PORT/x" ./run.sh score_tiers.py

# …and, when the artifact set is older than the index:
TORTOISE_DB_URI="docker://:@127.0.0.1:PORT/x" ./run.sh run_tiers.py --reindex

# 4. the claims pinned
uv run pytest tests/test_14911_layered_eval.py -v
```text

Artifacts: `out/tier-<profile>-<tier>.json` (26), `out/scores.json`, `out/run.log`. The raw SDK
event log is gitignored scratch, not evidence.
