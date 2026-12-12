---
title: "#14691 T1–T5 — clean run on a fresh graph at a81c3a9e"
type: log
domain: platform
doc_status: live
created: 2026-12-12
subjects.team: epistemic-team
aboutSubjects: Tortoise extraction graph, claim/Point dedup admission test
aboutObjects: "#14691, #14592, #14606, noise-corpus.json, xv14691_a81c3a9e"
---

# #14691 T1–T5 — clean run on a fresh graph at `a81c3a9e`

**Head measured:** `a81c3a9e2960cb61a0aec8ef4f19ae03cfe0b6e3` (`origin/main` at run time). ⛔ The head is
**inside the artifact** — `ingest-receipt.json` → `git_head`, written by `run_ingest.py::_git_head()`. It is not
a prose claim.
**Graph:** `xv14691_a81c3a9e` on **this lane's own** FalkorDB — the identity is `ingest-receipt.json` →
`graph_name` + `db_uri` `127.0.0.1:16394/tortoise_test_matrix`, an **ephemeral lane port**
(`fdb-lane-ba90c4af0e`), never the shared 6379 instance, never the dogfood/production tenant. **Fresh at
creation** is the receipt's own `empty_before` — `taxonomy {"Point": 0, "Event": 0, "Subject": 0, "Object":
0, "Source": 0}`, `structure_total 0`, `operators 0`, `source_rows 0` — an artifact field, not a prose claim.
`run_ingest.py::refuse_if_not_fresh` accepted the graph and would have refused a populated one.
**Disposable:** the container is released with `tools/test_lane.py down`; nothing in this run writes to a
graph or a record the product uses.
**Corpus:** the bundle's committed fixture `../corpus/noise-corpus.json`, **unchanged** — 6 documents,
**5,280 chars**, ingested twice (pass 1, then pass 2 with a distinct `-replay` session id).
**Model:** `deepseek-v4-flash` — the receipt's own `extraction_mode` is `llm:deepseek-direct` on every
capture. One run per side.
**Completeness:** **12 of 12 captures landed** — `passes[*].documents[*].ok` is `true` and
`result.status` is `"ok"` on every row; **0** `WriteNotLandedError`, **0** retries, **0** truncated,
**0** deadline aborts. Every count below has its own denominator; none is a lower bound.
**Cost:** **47** LLM calls, **338,321 prompt + 31,788 completion** tokens (370,109 total), **$0.028251**,
`calls_without_cost` **0 on all 47**, `retries` **0**, `truncated` **0**. ≈**70.1×** token amplification over
the 5,280-char corpus. First capture `2026-12-12T01:22:59Z`, last capture of pass 2 `2026-12-12T01:27:55Z`
(ack-sum **311.2 s**, ≈5m11s — the sum of the 12 captures' own `ack_seconds`, which is
**311.16**; ⚠️ it is *not* the sum of `stats.elapsed_s`, which is **266.5 s**).

## 0. What this run is

A repeat of the bundle's own procedure at a head **6 days newer** than `clean-e04e89e8/` (`e04e89e8`, the
previous clean run), on a graph created empty for it. Between the two heads the tree gained the changes this
issue's failure mechanisms are adjacent to — `#15808` (the lean contradiction/supersession seam), `#15814`
(`:Event` identity unification + the split-brain merge), `#15747`/`#15710` (raw-source grounding and the
standalone-telemetry boundary on the admission test) — which is exactly why the capstone's numbers needed a
reading at *this* head and not only at that one.

⚠️ **This bundle does not attribute any movement to those commits** — §10.1 says why, and the same six
documents already produce `Point 134 / 125 / 140 / 150 / 162` on a *first* ingestion across the five committed
samples. It reports the head.

## 1. The answer in one sentence

**No — a second reading of the same six documents still builds a second model of their claims: the entity
layer holds (Subject +0, Object +2, **zero** duplicate names across the 24 resolved entities) and the
relation leg does not multiply (17 rows written → 13), but the Point layer **doubles** (110 → 222, +112,
+101.8 %) — **36 of the 53** pass-2 point rows re-state a pass-1 Point, and while the **26** byte-identical
ones **fold onto the node they matched** (`content_hash_hit`, no duplicate minted) the other **10 restate a
pass-1 Point and are minted anyway** (**10 of 27** `new` rows = 37.0 %, with `rephrase_linked` **0** in every
capture) — the event-kind Point count **doubles** (40 → 80; ⛔ a count, not 40 proven re-mints — the artifact
cannot pair an Event with its twin, §3.3), the restatement pair still resolves to
**nothing shared**, and the one failing orphan and the whole claim layer are still named in the extractor's
words rather than the business's.**

Two of the five now **PASS** (T4, T5) where they failed at `e04e89e8` — see §2 and §10.

## 2. The five, as numbers

| # | test | target (from the issue) | measured | verdict |
|---|---|---|---|---|
| **T1** | duplicate multiplication | second ingestion adds ~**0** entities, ~**0** relations | `Point 110 → 222` (**+112**, +101.8 %) · `Event 9 → 19` (+10) · `Subject 10 → 10` (**+0**) · `Object 12 → 14` (**+2**) · `Source 6 → 12` (+6, one per re-upload) · `structure 91 → 174` (+83) · `operators 19 → 48` (+29) · **relation rows written 17 → 13 (−4)**; **11** distinct edges per pass, **15** across both, **4** of pass 2's edges new. Event-kind Points `40 → 80` — exactly double. Pass-2 point rows with a dedup verdict: **53** (`new` **27**, `content_hash_hit` **26**, `rephrase_linked` **0**, `merges` **0**, `deletions` **0**); **36 of the 53** restate a pass-1 Point — **26** of them hash-identical **folds** onto the existing node, **10** of the **27** `new` rows (37.0 %). **0** same-name entities across the 24 resolved. ⛔ `RULE_T1` grades **neither** relations **nor** source attachment, so both are reported beside the verdict and change none of it (§3). | **FAIL** |
| **T2** | same fact, two wordings | **+0 entities, +1 source link** | entity delta across the doc-06 ingest = `Object +3` (+ `Event +1`, excluded by `RULE_T1`'s reading) → **not zero** ❌ · source rows `+1` ✅ (`Source 6 → 12` over both passes; ⛔ the point→Source *link* is ungraded — D7) · **goal resolution: `shared` ids = `[]`** — doc-03 emits **1** goal point, doc-06 emits **2**, none reuses a doc-03 id ❌. doc-06's own ingest added `Point +13`, `Event +1`. | **FAIL** |
| **T3** | orphan share | low, **every orphan explainable** as standalone | orphan share **7 of 24 = 29.2 %** — the *majority* conjunct **passes** (70.8 % carry a written entity→entity edge) · traceability conjunct **fails on 1 of 7**: `the cold-chain temperature rule` (`agent-ops:rule`, best overlap **0.75**, doc-02). The other six clear the 0.8 band at **1.0**. Two of the seven have **0** neighbours on every door axis. ⚠️ The failing name **is** explained by the corpus text (§5) — the conjunct fails only under the **0.8** band; under the issue's *explainable* criterion and T5's 0.6 band it passes. | **FAIL** |
| **T4** | type collapse | decisions as the decision/event type, roles as Subjects, documents as Sources | flat distribution **non-degenerate** (`Point 222 · Event 19 · Subject 10 · Object 14 · Source 12`) ✅ · documents leg **6/6** ingested documents carry a Source, `sources_with_points` 12 ✅ · roles leg **4** Subject-layer role entities (`Sales Lead`, `Finance Director`, `Operations Lead`, `Priya Nair`) ✅, ⚠️ with `Priya Nair` a **typing finding** (§6), not clean role evidence · **decision leg: `decision_entities` has 1** — `revert to NordicFreight as delivery partner`, kind **`core:decision`** ✅ (`decisions_stated` 1; the decision wording in doc-05 also lands as a `statement` Point, which the leg records rather than hides). **12** distinct kinds used. | **PASS** |
| **T5** | invented connections | every sampled relation stated or directly implied | **30 relation rows sampled** (all 17 pass-1 + all 13 pass-2), **30 supported** — **28 verbatim, 2 paraphrase**, **0 `none`**. Predicate histogram `related` 13 · `ownedBy` 12 · `dependsOn` 3 · `hasPart` 1 · `serves` 1. ⛔ `ownedBy` is **not** scored as an invented edge even though 10 of its 12 rows are *stated* the wrong way round in the sentence: the writer reorients them to the declared direction (§7). Predicate wording axis ungraded (D6). | **PASS** |

**Three FAIL, two PASS. The capstone's closing condition — five green — is not met.** T1 is the failure mode
this issue exists to prevent, and on the matched `new`-row population it has not moved at all (37.0 % here,
40.7 % at `e04e89e8`) — the byte-identical fold works, and everything past it does not (§3.1).

## 3. T1 — the noise test, and the two mechanisms behind it

`RULE_T1` = 0 new Objects, 0 new Subjects, 0 same-name entities, and no pass-2 Point re-stating a pass-1
Point. **Two conjuncts fail**: Object **+2**, and **36 of 53** pass-2 point rows restating a pass-1 Point.
The entity-identity conjunct is **clean**: 24 entities resolved (14 objects + 10 subjects), **0** same-name
pairs.

⛔ **`RULE_T1` grades neither the relation term nor source attachment.** The issue's target reads "~0 entities
and ~0 relations … the new sources attach to the existing entities", but the committed rule has no relation
clause and no source-attachment clause. The relation figures below (17 → 13 rows written; 11 / 11 / **15**
distinct edges; **4** of pass 2's edges new) and the Source rows (6 → 12) are **reported beside the verdict
and change none of it** — the same disclosure `clean-e04e89e8/REPORT.md` §3 makes for its own run.

| axis | pass 1 | pass 2 | delta |
|---|---|---|---|
| `Point` | 110 | 222 | **+112** |
| `Event` | 9 | 19 | +10 |
| `Subject` | 10 | 10 | **0** |
| `Object` | 12 | 14 | **+2** |
| `Source` | 6 | 12 | +6 (one per re-uploaded document — expected) |
| `structure.total` | 91 | 174 | +83 |
| `operators` | 19 | 48 | +29 |
| `points_by_kind.statement` | 51 | 94 | +43 |
| `points_by_kind.event` | 40 | 80 | **+40 (exactly double)** |
| relation rows written | 17 | 13 | **−4** |
| distinct relation edges | 11 | 11 | union **15**, **4** new in pass 2 |

### 3.1 The byte-identical fold works; the paraphrase fold never fires

The pass-2 receipt carries **53** point rows with a dedup verdict: `new` **27**, `content_hash_hit` **26**,
`rephrase_linked` **0**, `merges` **0**, `deletions` **0**.

⛔ **`content_hash_hit` is a FOLD, not a mint.** `tortoise/dedup_classify.py:8-9` defines it as *"the claim
resolved to an existing node with byte-identical content (**no duplicate point minted**)"*, and the artifact
agrees: **26 of 26** of those rows carry a `point_id` that already exists in a pass-1 row, and **0 of the 27**
`new` rows do (`ingest-receipt.json` → `passes[].documents[].result.points[].point_id`). The byte-identical
arm therefore WORKS on this run — every one of those 26 folded onto the node it matched.

**The defect is the population that is not folded.** Of the **27** `new` rows, **10** still re-state a pass-1
Point at the 0.8 band — **10 of 27 = 37.0 %** — and `rephrase_linked` is **0** in every capture, so the
paraphrase arm resolves nothing at all. `clean-e04e89e8` recomputes its own run on the same `new`-row
denominator (**22 of 54 = 40.7 %**), so on the matched population this run is **not** worse; whole-row rates
are not comparable across the two runs because the `new`/hash mix differs (26 of 53 here, 9 of 63 there).

**The consolidation seam sees these duplicates and declines to fold them.** Across pass 2's **44** `ADD`
candidates, **22** carried a nearest prior at **≥ 0.8** overlap and were **all added**
(`stats.step_witness.consolidation` → `candidates[].near_miss`). ⛔ Only **14** of them name a FOLD-rung
refusal — `attachments`, `_attachments_preserved`'s "a fold would drop entities" guard (`#5006`); the other
**8** carry UPDATE-rung codes (`no_entity` **6**, `identity` **2**), and the module's own docstring forbids
reading those as the operative fold refusal (`tortoise/extractor_v2.py:10549-10567`, the `_near_miss_code`
docstring: *"on those pairs the NOOP rung refused too — unreported"*). So the load-bearing fact is the one
the artifact states directly — **all 22 were `ADD`, none was folded** — while the code names why an UPDATE
did not happen for 8 of them, not why a fold did not. ⚠️ This is a **separate population** from the
restatement leg above — near-misses are measured against consolidation
priors, not against the pass-1 write receipt — so it is named as the mechanism and is **not** added to T1's
number.

So the admission machinery is not absent, and its byte-identical arm works. What does not work is the next
rung: a restatement that is not byte-identical is either never offered to the fold (`rephrase_linked` 0) or
offered and refused by one of those gates, and a new Point is minted. This is `#14910`'s and `#15700`'s
subject; **it is not fixed at this head**.

⚠️ The sum of `stats.points` across pass 2's six captures is **46** while the dedup-verdict map carries **53**
entries, and the scorer's own denominator is 53. Three figures for one window, unreconciled — recorded as D8,
exactly as the bundle root records it, and **not** collapsed into one number here.

### 3.2 Retrieval budget: the ceiling again, in every capture

`capture_diagnostics.search.queries_run` is **15** in **all 12** captures — the `max_queries` ceiling — with
the legs ordered `object → event → point`, so the dedup leg only ever sees the remainder. Unchanged from
`clean-e04e89e8` §3.2, and unchanged is the point: this run does not measure whether re-ordering the budget
would clear T1, because that is a product trade (it starves object/event recall) and not a measurement.

### 3.3 The event layer is minted twice — an inference from the doubling, not a per-Point match

Event-kind Points are `40 → 80`, and `taxonomy.Event` is `9 → 19`. ⛔ The artifact cannot pair a pass-2
Event with its pass-1 twin: the typed full scan resolves **0 of 19** Events (`readback.json` →
`population_coverage.unresolved.event` = 19), so D2 stands and this is a doubling, not 40 proven re-mints.

## 4. T2 — the goal resolves to nothing, and the entity leg now adds three

The pair is `doc-03` → `doc-06`: the same goal, numerals (`40 / 18 / 22`) against words (`forty / eighteen /
twenty-two`). Token overlap between the two wordings is **0.24**, so the near-duplicate leg is never handed a
candidate — the same mechanism as `clean-e04e89e8` §4, unchanged.

- **Entities: FAIL.** The doc-06 ingest adds `Object +3` (Event +1 is excluded by `RULE_T1`'s reading).
  At `e04e89e8` this leg was **0**; here it is not, so the *entity* half of T2's target is no longer met.
- **Source link: +1 ✅, and the link itself is ungraded.** `sources` answers per-Source point counts, not
  point→Source links (D7), so "one thing, two sources" cannot be asked of the committed readback.
- **Goal resolution: FAIL.** doc-03 emits **1** goal point, doc-06 **2** candidates (**both** resolving to
  ids — `goal_point_candidates` holds 3 rows in total: 1 from doc-03, 2 from doc-06), and **`shared` is
  `[]`**. The fold path exists and works for byte-identical claims (26 folds, §3.1), but it is never handed
  this pair: the two wordings share **0.24** of their tokens and `rephrase_linked` is **0** in every capture,
  so nothing routes them to a fold.

Both wordings are traceable: `wording_a` vs doc-03 text **1.0**, `wording_b` vs doc-06 text **1.0**. The fact
is in the corpus twice and in the graph twice.

## 5. T3 — the share passes; the naming band does not

- Population: **24** entities — every entity the typed full scan resolves (14 objects + 10 subjects). Points
  are excluded because a Point's edges are epistemic bindings the write receipt does not enumerate (D9), and
  Events are excluded because the scan resolves none (D2).
- Orphans: **7 of 24 = 29.2 %**. The *majority* conjunct **passes** — 17 of 24 carry a written
  entity→entity edge.
- The failing conjunct is naming: `the cold-chain temperature rule` (`agent-ops:rule`) has best content-token
  overlap **0.75** against doc-02, below the 0.8 band. ⛔ The band is T1's restatement band, and the same
  row clears T5's 0.6 naming band — so this reads as a **name finding, not an invented entity**. The other
  six orphans sit at **1.0**.
- ⚠️ **The corpus DOES state that rule, so under the issue's own wording this orphan is explainable.**
  `corpus/noise-corpus.json` → `doc-02` turn 2: *"The cold chain must stay below 4 degrees Celsius at all
  times from our loading bay to the customer's door. There is no exception for short routes."* Name tokens
  `{cold, chain, temperature, rule}` score **3 of 4 against doc-02 as a whole** — `cold` and `chain` from
  that sentence, `temperature` from the auditor turn (*"requires a temperature log for every single
  delivery"*) — which is the scorer's own population (`score_t1_t5.py::t3` scores against the whole document
  text). Against the single quoted sentence it is **2 of 4**, because that sentence uses neither
  "temperature" nor "rule"; the missing token is the entity's own re-wording. **T3's FAIL therefore rests
  solely on the 0.8 restatement band, not on the orphan being unexplainable**; the scorer itself says so
  (`score_t1_t5.py`: *"this conjunct catches an invented NAME; it does not catch an entity that is real but
  not standalone"*). Recorded with both readings rather than one.
- Two of the seven orphans — the minted `core:decision` and `the cold-chain temperature rule` — have **0**
  neighbours on every door axis (`door_connected_total 0`). A decision with no edge to the agreement it
  revokes is the "connected model" failure in one row.

## 6. T4 — the structure is used, and the decision is now minted

`T4` **PASSES** at this head, where `clean-e04e89e8` failed it on one conjunct: `decision_entities` is
non-empty. The minted entity is `revert to NordicFreight as delivery partner`, kind **`core:decision`**.

- flat distribution: `Point 222 · Event 19 · Subject 10 · Object 14 · Source 12` — non-degenerate, every
  layer non-zero.
- kinds used: **12** — `core:organization` 4 · `core:role` 4 · `core:workflow` 3 · `agent-ops:rule` 3 ·
  `core:standard` 2 · `core:naturalPerson` 2 · `core:agreement` 1 · `core:target` 1 · `core:decision` 1 ·
  `product-strategy:capability` 1 · `product-strategy:requirement` 1 · `venture:actionItem` 1 (sum 24).
- role leg: 4 Subject-layer roles — ✅ for `Sales Lead`, `Finance Director` and `Operations Lead`, which are
  the corpus's role labels and are minted as `core:role`. ⚠️ **The fourth row is a typing finding, not role
  evidence:** `Priya Nair` is a natural person in the corpus (`doc-03`: *"Priya Nair (Sales Lead): Our goal is
  to reach 40 restaurant accounts by December"*) and is minted `core:role`, while `Marta Reyes` and
  `Dev Patel` — the same `"(Name) (Role):"` speaker pattern — are minted `core:naturalPerson`. The leg is
  satisfied by the three genuine roles; the fourth is the layer T4 grades showing a typing defect, so it is
  recorded beside the leg rather than inside it.
- documents leg: 12 Sources over 6 ingested documents, **6/6** covered, **0** documents without a source.
- ⚠️ **The mint is one entity, and this leg is a single-mint test.** `clean-e04e89e8` §6 recorded the same
  leg reading PASS/FAIL across its five committed samples on exactly this single-mint basis. §10.2 applies.

## 7. T5 — 30 supported, 0 flagged, and why `ownedBy` is not a false positive

30 relation rows sampled (all 17 pass-1 + all 13 pass-2 — 15 distinct edges, a row written in both passes
being sampled once per pass). **28 verbatim, 2 paraphrase, 0 unsupported.**

The row that caused the flag at `e04e89e8` is clean here, and the mechanism is a **name**, not orientation.
`clean-e04e89e8/out/t1-t5-score.json` → `tests.T5.unsupported[0]` is doc-05 pass 2
`renegotiation with NordicFreight --ownedBy--> Marta Reyes`, whose **source** trace was
`best_overlap 0.5` / `support: "none"` — an unsupported *source name*. At this head the same row reads
`renegotiating with NordicFreight` and scores **verbatim**.

⛔ **Orientation does not explain that difference, and was already in force there.** That run's own receipt
carries `orientation.outcome: "reversed_orientation"` rows (its pass 1 reorients **4** `ownedBy` edges),
and the bundle root's head note already has `#14790`'s fix in `31a320e392`. Nothing about `#14790` was
"landing" between the two runs, and **no movement here is attributed to it or to any other change** — §10.1
applies to this section too.

What IS a product property at this head, recorded because it is what keeps those rows traceable: **10 of the
12 `ownedBy` rows are stated with their ends the wrong way round** in the sentence and are **reoriented at
write** to the declared direction, carrying `orientation.outcome: "reversed_orientation"` with
`rule: "relation-orientation-reversed"` and evidence `declared-endpoint-label`. The stated→written pairs are
`core:naturalPerson → core:workflow` (4) → `core:workflow → core:naturalPerson`, `core:naturalPerson →
core:agreement` (2) → `core:agreement → core:naturalPerson`, `core:naturalPerson → venture:actionItem` (2) →
`venture:actionItem → core:naturalPerson`, and `core:role → core:workflow` (2) → `core:workflow → core:role`.
The `relation_write.reoriented` counter reads **5** on each pass.

⛔ **This is not a claim that orientation is now uniform:** `related` still carries 13 rows with no declared
endpoint kinds, and `hasPart`/`serves`/`dependsOn` are 5 rows total. The 2 remaining `ownedBy` rows carry
**no `orientation` block at all** (`orientation: null`, both in pass 2's `doc-02`) — no reversal was needed,
because the sentence's own direction already matched the declaration. ⛔ There is no `declared-ok` outcome in
the vocabulary the writer emits (`tortoise/relation_guards.py`: `as_asked` / `reversed_orientation`), and an
earlier draft of this sentence named one.

## 8. Held and vetoed resolutions — the same contributor, at the same size

Across the 12 captures: **11** `VETOED (kind_conflict)` lines, **18** `identity UNRESOLVED` (per-entity and
capture-summary), **6** `operator … HELD not minted` lines, **18** `S3 HOLD` occurrences across **15**
distinct lines — ⚠️ **12** occurrences / **9** distinct of those are the hold-summary lines
(`S3 HOLD (#10997)` ×6, `S3 HOLD (#11653)` ×6), and the other **6** are the `operator … HELD not minted`
lines, which carry `(#10997 S3 HOLD)` too: same channel, and the sets are disjoint, so the two figures are
not to be added — **4** `operator dropped: src/dst did not resolve to an
emitted point/event` lines, and **22** `admission test` warning occurrences across **17** distinct lines —
**9** demotion lines carrying **13** occurrences, and **8** variants of the reconciliation line ("a demotion
owes both Layer-1 reference sets …", whose stripped/dropped counts differ per capture) carrying the other
**9**. Hold integrity is sound:
`held_entity_operators_dropped` is **0** on every capture — the hold removes references and never silently
deletes an operator. ⛔ The 4 `operator dropped` rows are a *different* channel from the hold (the operator
path's own drop fall-through) and are warned, never silent; they are recorded here because a bare "0 operator
drops" would read as no operator loss at all.

This is a contributor to T1's Point growth (a restatement that cannot attach still becomes a new Point) and to
T3's orphans (the hold strips the structural references). It is reported as a measured mechanism, not as a
cause attributed to any commit (§10.1).

## 9. Door findings and gaps (recorded, never worked around)

- **D1 — `graph_overview("namespaces")` carries no kind names — STILL OPEN.** `readback.json` →
  `overview.namespaces[0]` is `{"namespace", "name", "kind_count"}`; no kind-name list. Unchanged from the
  bundle root.
- **D2 — the typed full scan does not enumerate Events** (`population_coverage.unresolved.event = 19` of 19
  — `readback.json` has no top-level `coverage` key). T1's Event
  counts come from the graph's taxonomy, and no Event can be an orphan under T3's population.
- **D6 — the predicate axis is not graded** (prose vs ontology names). Reported: **0 of 30** sampled rows
  carry their predicate's wording in a co-stated document.
- **D7 — "one thing, two sources" cannot be asked.** The `sources` door answers per-Source point counts, not
  point→Source links. T2's second target is therefore ungraded, not passed.
- **D8 — three Point totals for one pass-2 window**: `taxonomy_point_delta` **112**,
  `points_by_kind`/`structure` delta **83**, `receipt_reported_points` **46** (the sum of `stats.points` over
  pass 2's six captures; `t1-t5-score.json` → `tests.T1.point_totals_do_not_reconcile.pass_2`), and a fourth
  receipt-internal count of **53** rows carrying a dedup verdict. The first two **agree** once operator Points are counted —
  `222 = 174 + 48` and `112 = 83 + 29` — so the graph agrees with itself and the receipt does not agree with
  either. Unreconciled, recorded.
- **D9 — T3 grades ENTITIES, so the orphan share of POINTS is unmeasured.** The population is the 24
  resolvable entities against 222 Points. `t1-t5-score.json` → `tests.T3.population.note` records it, and ⛔
  that note reads *"recorded as a gap (REPORT §8)"*, which is **the bundle root's numbering**
  (`../REPORT.md` §8 is "Gaps — what this bundle does NOT measure", and its item 2 is exactly this gap) —
  in *this* report the gaps are §9. **Do not re-point the string to §9:** it is one shared string emitted by
  `score_t1_t5.py` for every bundle, so patching it here breaks the root, whose §9 is a different section.
  The Point layer is where T1 fails worst, so this is the largest
  unmeasured axis in the bundle, not a footnote.
- **NEW · `namespace_scan_pairs` is empty (`[]`).** The readback's namespace-qualification probe produced no
  pair to compare, so the bare-kind-versus-qualified-kind question the bundle root raised as D3 has **no
  reading at this head** — an empty probe is not evidence that the bare kind resolves. Recorded, not worked
  around, and not scored.
- **NEW · no door answers "what was decided, and why".** The minted `core:decision` now exists (§6), but it
  carries no edge to the agreement it revokes and no door resolves a decision sentence to it — the decision
  sentence still lands as a `statement` Point. Recorded as a gap; not filed as a new issue (this issue's own
  instruction).

## 10. What this does NOT establish

1. **Anything attributable to a commit.** One run per side. The same six documents produce
   `Point 134 / 125 / 140 / 150 / 162` on a *first* ingestion across the five committed samples — **this run's
   first ingestion is 110, below that whole range** — so extraction variance is larger than any difference
   this report reads. **No movement in the five tests is attributed to `#15808`, `#15814`, `#15747`/`#15710`,
   or any other change.** The comparison against `clean-e04e89e8` in §2 is **direction-only corroboration**,
   and every verdict here stands on this run's own artifacts alone.
2. **That T4's PASS is stable.** It rests on **one** minted `core:decision`. The leg flipped on a single mint
   between the two earlier clean runs and it is the same single-mint basis here.
3. **That T5's 0-unsupported generalises.** 30 rows, one graph, one run.
4. **Behaviour or cost on a production-sized graph.** This graph holds 222 Points at the end.
5. **The point-leg budget alternative** (§3.2) — a product trade, not measured here.
6. **The non-byte-identical fold's fix.** T1 names the population that is not folded (**10 of 27** `new` rows
   restating a pass-1 Point, `rephrase_linked` **0**) and the gates that refuse the fold (**22** pass-2
   near-misses at ≥ 0.8, §3.1). It does not measure what a fix would do; that is `#14910` / `#15700`.

## 11. Reproducing

Same recipe as the bundle root, `clean-c70009db/REPORT.md` §7, with both overrides:

```bash
uri="$(uv run python tools/test_lane.py uri)" || exit 1
eval "$uri"                                       # sets TORTOISE_DB_URI
export TORTOISE_GRAPH='xv14691_a81c3a9e'          # a NEW empty graph
export TORTOISE_OUT="$(git rev-parse --show-toplevel)/docs/evidence/14691-noise-validation/clean-a81c3a9e/out"
export DEEPSEEK_API_KEY='…'                       # ingest only
B=docs/evidence/14691-noise-validation
./$B/run.sh "$B/run_ingest.py"      # 12 captures, 47 calls, $0.028251
./$B/run.sh "$B/run_readback.py"    # no model call
./$B/run.sh "$B/score_t1_t5.py"     # no graph, no network
```

⛔ `score_t1_t5.py` takes **no path arguments** — it reads `ingest-receipt.json` and `readback.json` from
`$TORTOISE_OUT` (its `load()` resolves against `OUT`). Exporting `TORTOISE_OUT` for the ingest and readback
and then scoring **without** it re-scores the bundle root's artifacts and silently writes nothing new here;
that is how this lane's first scoring pass produced a byte-identical copy of the root artifact. Export it for
all three.

`run_readback.py` refuses when the receipt names a different graph **or db**, and `score_t1_t5.py` refuses
when `readback.json` and `ingest-receipt.json` disagree — both arms are in `clean-c70009db/REPORT.md` §7.

⚠️ `tests/test_14691_noise_evidence.py` pins the **bundle root's** artifacts and report (the `31a320e392`
run). It does not read this directory, so its green is evidence about that run and **not** about any number
above. Every figure here is checked against `out/*.json` in §2–§8 and nowhere else.
