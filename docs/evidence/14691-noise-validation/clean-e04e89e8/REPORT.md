---
title: "#14691 T1–T5 — clean run on a fresh graph at e04e89e8"
type: log
domain: platform
doc_status: live
created: 2026-12-06
subjects.team: epistemic-team
aboutSubjects: Tortoise extraction graph, claim/Point dedup admission test
aboutObjects: "#14691, #14592, #14606, noise-corpus.json, xv14691_e04e89e8"
---

# #14691 T1–T5 — clean run on a fresh graph at `e04e89e8`

**Head measured:** `e04e89e8dcc8eb2449778b454cc53093f96490d8` (`origin/main` at run time). ⛔ This head is
**inside the artifact** — `ingest-receipt.json` → `git_head`, written by `run_ingest.py::_git_head()`. It is
not a prose claim corroborated by a graph label, which is the defect `clean-c70009db/REPORT.md` §6.1 recorded
about itself.
**Graph:** `xv14691_e04e89e8` on **this lane's own** FalkorDB — the identity is `ingest-receipt.json` →
`graph_name` + `db_uri` `127.0.0.1:16393/tortoise_test_matrix`, an **ephemeral lane port**, never the shared
6379 instance, never the dogfood/production tenant. **Fresh at creation** is the receipt's own `empty_before`
(taxonomy all zero, `structure.total 0`, `operators 0`) — an artifact field, not a prose claim; the
container's own id is carried by no artifact in this bundle, so it is not asserted here.
**Disposable:** the container is released with `tools/test_lane.py down`; nothing in this run writes to a
graph or a record the product uses.
**Corpus:** the bundle's committed fixture `../corpus/noise-corpus.json`, unchanged — 6 documents,
**5,280 chars**, ingested twice (pass 1, then pass 2 with a distinct `-replay` session id).
**Model:** `deepseek-v4-flash` (the extraction default), one run per side.
**Completeness:** **12 of 12 captures landed** — `passes[*].documents[*].ok` is `true` and
`result.status` is `"ok"` on every row, 0 `WriteNotLandedError`, 0 retries, 0 truncated. Every count below has
its own denominator; none is a lower bound. ⛔ **When this report calls a run or a bundle "clean" it means
that, and only that** — all twelve captures landed. It is **not** the graph audit's `clean` flag, which is
`false` on all five committed receipts (including this one), so a reader who checks
`graph_overview_after.audit.summary.clean` will find `false` there without the run being incomplete. (⛔ Name the
parent: the *post-run* audit is the one that reports `false` — `empty_before.audit.summary.clean` is `true`, as
it should be for a fresh graph.) The word is also used of a *leg* passing (§4's "the
entity leg is clean") and of a relation set being duplicate-free (§3's "not clean on re-ingestion") — a
different subject, stated here so the three senses are not conflated.
**Cost:** 46 LLM calls, **329,093 prompt + 46,071 completion tokens** (375,164 total), **$0.0325**, and
`calls_without_cost` is **0 on all 46 calls** — the product priced its own extraction on this run (the
`31a320e392` run recorded `cost_usd: 0.0` on all 47). ≈71× token amplification over the 5.3k-char corpus.
**Wall clock:** first capture `2026-12-06T20:24:29Z`, last capture of pass 2 `2026-12-06T20:27:33Z` (3m04s).

## 0. What this run is

A repeat of the bundle's own procedure at a head **1 day 16 h newer** than `clean-c70009db/` (`c70009dbbb`,
2026-12-04 22:08 -0500), on a graph created empty for it, so the acceptance bar this issue states — *five
numbers on a fresh graph* — has a measurement at the head that includes `#15452`/`#15453` (the NAND write-door
fix) and the tenant consolidation.

`refuse_if_not_fresh` accepted the graph and would have refused a populated one; the receipt's own
`empty_before` is `taxonomy {"Point": 0, "Event": 0, "Subject": 0, "Object": 0, "Source": 0}`,
`structure.total 0`, `operators 0`.

## 1. The answer in one sentence

**No — a second reading of the same six documents still builds a second model of their claims: the entity
layer holds (Subject +0, Object +1, no duplicate names) and the relation leg writes fewer rows on
re-ingestion (15 → 10) while still minting 4 edges pass 1 never wrote — 18 distinct edges across the two
passes against pass 1's 14 — but the Point layer grows 162 → 299 (+137, +85%), **22 of the 54** newly minted pass-2 Points
re-state a pass-1 Point at the 0.8 band (40.7 % — and the other **9** of the 63 rows are not new at all: they
resolved to the existing pass-1 node and minted nothing), the graph's event-kind Point count doubles (40 → 80 —
that a given sentence's event is re-minted is an **inference from the doubling, not a per-Point match**; D8 says
why the artifact cannot count it), no
decision is minted as a decision-kind entity, and two of the six orphans and the single unsupported relation
are names the extractor coined rather than words the business used.**

## 2. The five, as numbers

| # | test | target (from the issue) | measured | verdict |
|---|---|---|---|---|
| **T1** | duplicate multiplication | second ingestion adds ~**0** entities, ~**0** relations | `Point 162 → 299` (**+137**, +84.6 %) · `Event 13 → 25` (+12) · `Subject 10 → 10` (**+0**) · `Object 14 → 15` (**+1**) · `Source 6 → 12` (+6, one per re-upload) · `structure 132 → 247` (+115) · `operators 30 → 52` (+22) · **relation rows written 15 → 10 (−5)**, though **4** of pass 2's **9** distinct edges are new — **18** distinct across both passes vs pass 1's **14** (§3). pass-2 dedup verdicts `new` **54**, `content_hash_hit` **9**, `rephrase_linked` **0**, `merges` **0** — **22 of the 54 `new` rows restate a pass-1 Point** (40.7 %), and the **9** `content_hash_hit` rows resolved to the existing pass-1 node and minted nothing (the score artifact's `restated_points_pass_2` reports **31 of 63** over the whole receipt-row population, which counts those 9 pre-existing nodes; see §3 mechanism 1). Event-kind Points **40 → 80** — exactly double. | **FAIL** |
| **T2** | same fact, two wordings | **+0 entities, +1 source link** | entity delta across the doc-06 ingest = `Object 0 + Subject 0` = **0** ✅ · source rows `5 → 6` = **+1** (⛔ the point→Source *link* itself is ungraded — D7) · **goal resolution: `shared` ids = `[]`** — doc-03 emits **1** goal point, doc-06 emits **4** candidates, none reuses a doc-03 id ❌. doc-06's own ingest added `Point +26`, `Event +2`. | **FAIL** |
| **T3** | orphan share | low, **every orphan explainable** as standalone | orphan share **6 of 24 = 25 %** — the *majority* conjunct **passes** (75 % carry a written entity→entity edge) · traceability conjunct **fails on 2 of 6**: `cold-chain below 4 degrees rule` (best **0.75**, doc-02) and `chilled-goods operation` (**0.667**, doc-02). The other four clear the 0.8 band exactly or near-exactly (`temperature log`, `cold chain`, `food safety auditor`, `the ColdPath cold-chain audit`). | **FAIL** |
| **T4** | type collapse | decisions as the decision/event type, roles as Subjects, documents as Sources | flat distribution **non-degenerate** (`Point 299 · Event 25 · Subject 10 · Object 15 · Source 12`) ✅ · documents leg **6/6** ingested documents carry a Source, `sources_with_points` 12 ✅ · roles leg **4** Subject-layer role entities (`Sales Lead`, `Finance Director`, `Operations Lead`, `food safety auditor`) ✅ · **decision leg: `decision_entities: []`** — the artifact's `decisions_stated: 3` counts decision-worded Points (all from doc-05; the corpus has exactly **two** literal `Decision:` sentences, doc-01 and doc-05, and doc-01's landed as *"ColdPath Logistics is our chosen delivery partner"*, which the scorer's matcher does not catch), and every one lands as a `statement` Point; **no `core:decision` entity is minted**. **8** distinct kinds used. | **FAIL** |
| **T5** | invented connections | every sampled relation stated or directly implied | **25 relation rows sampled** (all 15 pass-1 + all 10 pass-2 — **18 distinct edges**, a row written in both passes being sampled once per pass), **24 supported** — **14 verbatim, 10 paraphrase**, **1 `none`**: `renegotiation with NordicFreight --ownedBy--> Marta Reyes` (source name best overlap **0.50**). ⛔ **The edge itself is stated verbatim in doc-05**: *"Marta Reyes owns renegotiating with NordicFreight."* — see §7. Predicate histogram `ownedBy` 13 · `related` 7 · `dependsOn` 3 · `managedBy` 1 · `IMPL` 1. | **FAIL** |

**Five FAIL. The capstone's closing condition is not met.** Two of the five (T3, T5) fail on the measurement's
own band while the relation/referent **is** in the text — §5 and §7 say exactly which, and neither is
reported as an invented edge.

## 3. T1 — the noise test, and the three mechanisms behind it

`RULE_T1` = 0 new Objects, 0 new Subjects, 0 same-name entities, and no pass-2 Point re-stating a pass-1
Point. **Two conjuncts fail**: Object **+1** and **22 of the 54** `new` rows restating a pass-1 Point (the score
artifact's `31 of 63` is the whole-receipt-row population, of which the 9 `content_hash_hit` rows minted nothing —
see mechanism 1 below).

What grew, and what did not:

| axis | pass 1 | pass 2 | delta |
|---|---|---|---|
| `Point` | 162 | 299 | **+137** |
| `Event` | 13 | 25 | +12 |
| `Subject` | 10 | 10 | **0** |
| `Object` | 14 | 15 | **+1** |
| `Source` | 6 | 12 | +6 (one per re-uploaded document — expected) |
| `structure.total` | 132 | 247 | +115 |
| `operators` | 30 | 52 | +22 |
| relation rows written | 15 | 10 | **−5** |
| distinct relation edges, cumulative | 14 | 18 | **+4** |

⛔ **`relation rows written` is a per-pass write-receipt row count, not the graph's edge population** — the
artifacts are `t1-t5-score.json → tests.T1.relations.{written_pass_1,written_pass_2}` (15 / 10), and the graph
holds **152** edges at the end (`ingest-receipt.json → graph_overview_after.audit.edge_count`), most of them
Source/Point plumbing. The honest reading of the relation leg is the row below it, derived from the write
receipts themselves: **14 distinct `(predicate, src_id, dst_id)` triples in pass 1, 9 in pass 2, 18 in the
union — so 4 of pass 2's 9 edges are new**, and 9 of pass 1's 14 were not re-written. Two of the four are
unambiguously new edges rather than re-statements: the `ownedBy` out of `1a24d0a50f2-33daa4861929`
(`renegotiation with NordicFreight`, `createdAt 2026-12-06T20:27:31` — pass 2, so the node did not exist when
pass 1 wrote) and the `IMPL` into `restaurant account definition`, which no pass-1 relation row names. So the
relation leg is **not clean on re-ingestion** either; ⛔ `RULE_T1` does not grade relations at all, so this
figure is reported beside the verdict and changes none of it.

The two layers behave differently, and the difference is the finding: **entity identity holds; the claim layer
does not.** The `+1` Object is **one genuinely new entity**, `renegotiation with NordicFreight`
(`core:workItem`, created `20:27:31` — pass 2) — not a second copy of an existing one. ⚠️ The graph also holds
**two** `core:goal` entities, and **both were created in pass 1** (`restaurant account growth goal` by doc-03
at `20:25:10`, `the 40 restaurant accounts by December growth goal` by **doc-05** at `20:25:44`, which restates
the goal — *"The goal of 40 restaurant accounts by December stands"*). That is why T2's doc-06-window
entity delta is 0: the duplication is a T2-class defect **inside pass 1**, not T1's +1.

Three mechanisms, each measured in this run:

1. **The dedup path resolves what it is handed, and mints the rest.** Of pass-2's 63 receipt rows, **54 carry
   `dedup: "new"`** (not recognised at all) and **9 carry `content_hash_hit`** — those 9 **resolved to the
   existing pass-1 node**: all nine carry a `point_id` already present in a pass-1 `points[]` row, and
   `content_hash_hit` means *no duplicate point was minted* (`tortoise/dedup_classify.py`,
   `tortoise/write_verb.py`, `tortoise/sdk.py`). So the duplicate growth is **22 of those 54 `new` rows
   restating a pass-1 Point at the 0.8 band (40.7 %)**, not the 31 of 63 the score artifact reports over the
   whole row population. `rephrase_linked` fires **0** times in both passes, and the near-duplicate counter
   `merges` is **0** for every document, which is the mechanism: the paraphrase leg never fires, so a
   re-wording is minted as
   `new`. This is an **admission-test failure** — the identity that would merge exists and the `new` rows are
   never handed it.
2. **The lookup that would find the prior did not run.** All **12** captures carry an `S3 identity partial`
   warning; **11 report a non-zero unchecked count** (pass-2 doc-06 carries the sibling sentence — *"part of the
   lookup did not run … but every candidate's own query ran"*, i.e. zero unchecked there). Counted per capture:
   **37 of 115** pass-1 candidates went unchecked, **37 of 98** pass-2 (doc-06's denominator is not
   recoverable — the envelope does not carry `result.identity`). The stated cause is unchanged since
   `remeasure-0187bd5791/`: `stats.search_queries` is **exactly 15 in all 12 captures** — the `max_queries`
   ceiling — and the legs are iterated `object → event → point`, so the dedup leg only ever gets the
   remainder.
3. **Event-kind Points double.** `points_by_kind.event` **40 → 80**, exactly double — that is **measured**. ⛔ That
   a *given sentence's* event is re-minted is an **inference from the count doubling, not a per-Point match**:
   `tests.T1.rule` states in the artifact's own words that "an event-kind Point re-minted for an already-stated
   sentence CANNOT be counted from this artifact, and this rule does not claim to count it", and D2 (the typed
   full scan does not enumerate Events, `unresolved.event` 25 of 25) means no match can be checked through the
   doors either. The doubling is the witness; the per-Point claim is not.

⛔ **D8 still stands, unreconciled:** for **pass 2** — one window — there are **three** totals, named exactly as
`tests.T1.point_totals_do_not_reconcile` names them (and as both earlier bundle reports name them —
`clean-c70009db/REPORT.md` §5, and the root bundle's report in its door-findings list): `taxonomy_point_delta` **137**, `pointkinds_delta` **115**
(`statement +75 / event +40`), `receipt_reported_points` **58**. ⛔ **The two graph-side totals are not a
mystery — they differ by exactly the operator Points:** `structure.total` counts the **non-operator** `:Point`
nodes and `structure.operators` counts the rest (`tortoise/sdk.py::_summarize_structure`; the kind list reuses
the same non-operator predicate, so `pointkinds` sums to `total`, not to `taxonomy.Point`), and
`taxonomy.Point` counts every `:Point` label. Measured: **299 = 247 + 52**, and in this window
**137 = 115 + 22** — the `operators` delta, 30 → 52 (§3's own table). So the graph side **reconciles**; what
stays unreconciled is the artifact's own pair — the receipt's statement-only units against the graph — which
is the cause `point_totals_do_not_reconcile.why` names (*"the graph mints event-kind Points internally"*). A
**fourth**, receipt-internal figure is **63**, the `points[]` row count — **not one of the three**, and carried
here only because it is the denominator of the 31/63 ratio; **65** is pass 1's `stats.points`, a different
window, shown only because D8's arithmetic is usually read across both passes. The restatement share is
computed over the population `RULE_T1` names (the receipt's rows) and is stated with its denominator for that
reason.

## 4. T2 — the goal resolves to nothing, and the entity leg is clean

The two wordings are byte-identical to the fixture's `wording_a`/`wording_b` (overlap **1.0** each against
doc-03/doc-06; **0.24** against each other). doc-06 restates the fact as **words** — *"forty restaurant
accounts … eighteen today … twenty-two are outstanding"* — against doc-03's **numerals** — *"40 … 18 … 22"*.

- The **entity leg passes**: doc-06's ingest added `Object 0` and `Subject 0` (Event excluded by the rule).
- The **resolution leg fails**: doc-03 produced **1** goal point, doc-06 produced **4** candidates, and the
  shared-id set is **empty**. Every one of doc-06's four ids is unresolved in doc-03.
- The retrieval probe returns the **pass-2 duplicate above the original**: *"What is the goal of restaurant
  accounts?"* ranks `doc-06` first and `doc-03-replay` fourth; *"How many restaurant accounts…"* ranks
  `doc-03-replay` first.

**Classification: admission-test failure at the retrieval layer.** There is no shared content token for the
numbers (`40` vs `forty`), so the near-duplicate leg is never handed a candidate to fold. The **byte-identity
fold** does resolve what it *is* handed — mechanism 1 above records the **9** `content_hash_hit` rows resolving
to the existing pass-1 node — while the **paraphrase/merge** path never fired in this run (`merges: 0`,
`rephrase_linked` **0** in both passes). ⛔ Those are different seams: `content_hash_hit` is the
byte-identical fold (`tortoise/dedup_classify.py`), `merges` is the near-duplicate merge counter
(`tortoise/near_dup_merge.py`), and `deletions` is the **D5 explicit-retraction** counter — three paths, and
only the first ran. Nothing here says the merge machinery fired — and ⛔ `deletions: 0` is **not** a fourth
witness: this corpus states no retraction, so it is 0 whatever the merge path did.
Named gap — the rule's "carrying two sources" leg is **not
graded** (D7: the `sources` door answers per-Source point counts, not point→Source links).

## 5. T3 — the share passes; the naming band does not

Population: the **24** entities the typed full scan resolves (of a graph holding **15 Objects + 10 Subjects**,
25 entities; `coverage.unresolved` is `object 1, subject 0, event 25`). Orphan = no entity→entity edge in
either pass's `relation_write`.

| orphan | kind | name traceability | why it is standalone |
|---|---|---|---|
| `temperature log` | `core:standard` | **exact** (doc-02/03/04) | a rule object with no declared containment parent |
| `cold chain` | `core:standard` | **exact** (doc-02/03/06) | idem |
| `food safety auditor` | `core:role` | **exact** (doc-02) | a role with no team/holder edge minted |
| `the ColdPath cold-chain audit` | `core:review` | **1.0 near-match** (doc-05; no exact span) | an event-like review with no `hasPart` |
| `cold-chain below 4 degrees rule` | `core:standard` | **0.75** (doc-02: *"The cold chain must stay below 4 degrees Celsius"*) | re-wording; the words are in the text, `rule` is the extractor's |
| `chilled-goods operation` | `core:workflow` | **0.667** (doc-02: *"…on chilled goods?"*) | generalised into a workflow noun the corpus never uses |

⛔ **Read this as a NAME finding, not as invention.** At T5's 0.6 naming band both rows clear it (0.75 and
0.667); at T1's 0.80 restatement band — the band `RULE_T3` borrows — they do not. ⚠️ **A recurrence, and the
three runs do not share one shape** — those three being the two earlier **fresh-graph** runs §8's table names
(`31a320e392`, `c70009dbbb`) and this one, which is the population the counts below are over:
`chilled-goods operation` (**0.667**, doc-02) is below the 0.8 band in **all three** of them — the one row they
share. The rows joining it in the earlier runs score lower still:
`the ownership map` (**0.500**, doc-04) in both, and `the cold-chain rules as operational preferences`
(**0.600**, doc-02) in the root run. This run's second row, `cold-chain below 4 degrees rule` (**0.75**), is
the closest of the seven to clearing the band, and it misses on the `rule` suffix alone.

**The substantive defect T3 exposes is the missing producer, not the band:** 5 of the 6 orphans are
description-like kinds (`core:standard` ×3, `core:workflow`, `core:review`) for which the extractor emits
*claims about* the entity and never an entity→entity edge. They are mentioned (their door `points` count is
1–14) and structurally isolated (`operators/documents/events/subjects/objects/sessions` all **0**). The
`orphans_by_door` answer is **0 of 24**, and it does not refute this: it counts a Point *mention* as a
connection, which is the instrument defect the previous report retired (§4 there).

## 6. T4 — the structure is used; the decision is not structured

Three of four legs pass (flat distribution non-degenerate, documents 6/6, roles 4 Subject-layer entities).
The **decision leg fails**: `decisions_stated: 3`, `decision_point_kinds: ["statement"]`,
`decision_entities: []`. The corpus says *"Decision: we choose ColdPath Logistics as our delivery partner"* and *"Decision: we revert to
NordicFreight as our delivery partner and we stop using ColdPath Logistics"* — both land as `statement`
Points, and no `core:decision` node exists among the **24** entities the typed full
scan resolves (`readback.json → population_coverage.resolved`, `14` Object + `10` Subject),
nor in `entity_kinds_seen` (8 kinds; `core:decision` is not one of them). ⛔ The Events are outside that
population (D2), so this is a statement about the resolved entity layer, not about every node in the graph.

**Classification: wrong kind / missing producer for the decision entity** — the decision is narrated, not
structured. This is not a regression of one commit: across the **five** committed samples T4 reads
**PASS, PASS, FAIL, PASS, FAIL** (13, 12, 11, 11 and 8 kinds). **Two** runs mint no `core:decision` at all;
the **three** that do mint **one**, and the two nodes that carry a distinguishable name disagree —
`the delivery partner decision` (bundle root, and again at `c70009dbbb`) vs `delivery partner selection`
(`0187bd5791`'s before side) — so even when minted the identity is not stable. ⛔ The verdict sequence is
**instability, not a trend**: it fails whenever the single mint does not happen, and one Model proposal either
appears or does not.

## 7. T5 — 24 supported, 1 flagged, and that one is stated in the text

Sampling rule: every relation either pass's write receipt says it wrote — 15 + 10 rows, **18 distinct edges**
(the last two rows of §3's table derive the same population). Tiers: **14 verbatim**
(both endpoint names in one document), **10 paraphrase** (an endpoint is the extractor's own re-wording at
≥ 0.6), **1 `none`**.

That one row is `renegotiation with NordicFreight --ownedBy--> Marta Reyes` (pass 2, `structural`,
`src_kind core:workItem`). doc-05 states it: **"Marta Reyes owns renegotiating with NordicFreight."**
The band scores it 0.50 only because it has **no stemming**: `renegotiation` and `renegotiating` are
different tokens, so `{renegotiation, nordicfreight} ∩ {renegotiating, nordicfreight, …}` = 1 of 2.

**Classification: instrument band (morphological), NOT an invented connection.** ⛔ Stated plainly because
the opposite reading is available and wrong: on this sample the extractor invented **0** edges. What the row
*does* expose is the naming defect T3 also finds — the extractor coins a noun (`renegotiation`, `… rule`,
`… operation`) where the business used a verb or a phrase, and a token band cannot see the inflection. The
practical consequence is the one T6 measured: **a renamed entity is not addressable by the name the business
uses**.

## 8. A cross-cutting mechanism this run measures: the wrong-kind resolution, vetoed, then held

**57 hold/veto warning lines across 12 captures**, in **four** shapes (the report counts lines, and the
`NAND refused by the cross-arm veto (#14983)` family is excluded from that total): **14**
`resolution … VETOED (kind_conflict)` · **21** lines matching `identity UNRESOLVED` — of which **14** are the
per-entity `entity '<name>' — identity UNRESOLVED … HELD, not created` form and **7** are the per-capture
`S3 HOLD (#10997): N candidate(s) held — identity UNRESOLVED` summary · **15**
`operator endpoint HELD not minted (#10997 S3 HOLD)` · **7** `S3 HOLD (#11653)`. The §8 table's
"held-entity warnings" column is the **21** `identity UNRESOLVED` lines (14 + 7). The **14** per-entity
`HELD, not created` lines equal `held_entities` on **every** row of that table — 8/8, 11/11, 16/16, 10/10, 14/14 —
and per capture, not only per run. ⛔ **Not all of them are the veto's:** in `0187bd5791`/after and `c70009dbbb`
one per-entity line carries `(disambiguation_undecided)` rather than `(vetoed)`, so the `(vetoed)`-reason subset
is **15 of 16** and **9 of 10** there (8/8, 11/11 and 14/14 here); the two populations are different and must not
be interchanged — a reader who counts only `(vetoed)` lines and compares them to `held_entities` will see a
difference that is the reason suffix, not a missing hold;

- `resolution '<name>' → <id> VETOED (kind_conflict)` — the identity door proposes an id of the **wrong
  kind**. Measured: pass-2 doc-05 resolves the **organization** names `ColdPath Logistics` → `1a24d08b065`
  and `NordicFreight` → `1a24d08b073`, both of which are **`core:agreement`** nodes (`the ColdPath delivery
  partnership`, `the NordicFreight delivery partnership`). Same shape in pass 2 for `cold chain temperature
  rule` → a **`core:standard`** id (`cold-chain below 4 degrees rule`) and `temperature log requirement` →
  also a `core:standard` id (`temperature log`).
- `entity '<name>' — identity UNRESOLVED (vetoed): HELD, not created` — the consequence. The veto is
  **correct** (merging an organization into an agreement would corrupt the graph), and the cost is the link:
  the restated claim can no longer attach to the entity that already exists, and its carriers have the
  reference stripped (`stats.held_entity_refs_stripped`).

| Magnitude, per run, same corpus | `kind_conflict` vetoes | held-entity warnings | `stats.held` | `held_entities` | refs stripped |
|---|---|---|---|---|---|
| `31a320e392` (bundle root) | 8 | 14 | 11 | 8 | 20 |
| `remeasure-0187bd5791/before` | 13 | 17 | 17 | 11 | 35 |
| `remeasure-0187bd5791/after` | 15 | 23 | 17 | 16 | 46 |
| `c70009dbbb` (clean — 12/12 landed) | 9 | 16 | 11 | 10 | 39 |
| **`e04e89e8` (this run)** | **14** | **21** | **18** | **14** | **44** |

So the mechanism is **not new at this head** — it is present in **every** committed run. This run is larger than
the two earlier **fresh-graph** runs (`31a320e392`, `c70009dbbb`) but it is **not the largest of the five**:
`remeasure-0187bd5791/after` is above it on four of the five columns (15 vetoes · 23 held-entity warnings ·
16 `held_entities` · 46 refs stripped). It is a
**contributor** to T1's Point growth (a restatement that cannot attach still becomes a new Point) and to T3's
orphans (the hold strips the structural references). It is reported here as a measured mechanism, not as a
cause attributed to any commit — §10.1 explains why no such attribution is available.

Hold integrity is otherwise sound in this run: **0 S4 errors**, and `held_entity_operators_dropped` is **0 on
every capture** — the hold removed references and never silently deleted an operator. ⛔ **That counter is not
a count of all operator loss, and this run did lose operators by a different route:** the same receipt warns
**10** `operator dropped: src/dst did not resolve to an emitted point/event` lines (pass 1 doc-05 **6**, pass 2
doc-05 **4**) — an endpoint that never became a Point or Event. They are warned, never silent, so the hold's
own integrity claim above stands; they are recorded here because a bare "0 operator drops" would read as no
operator loss at all. ⛔ **That template is not `#10999`'s channel:** it is emitted on the operator path
(`tortoise/extractor_v2.py`, the operator-emission drop fall-through, whose neighbouring machinery is `#2552`
mint-before-wire and `#10997` S3 HOLD), and `#10999` is the *entity↔entity relation* channel, which warns with
its own template and is counted separately by `stats.relations_dropped` — **31** here. A fixer sent to
`#10999` would find those 31 relation drops, not these 10 operators. This report does not measure their
effect on the five tests.

## 9. Door findings and gaps (recorded, never worked around)

- **D1 — `graph_overview("namespaces")` carries no kind names — STILL OPEN here.** Unchanged from the bundle
  root, and *not* to be confused with the direction gap below: this run's `readback.json` →
  `overview.namespaces[0]` is `{"namespace", "name", "kind_count"}`, the same three fields, with no kind-name
  list.
- **D10 — an edge's direction is now readable (CLOSED at this head; a separate gap, never the root's D1).**
  `explore_connections` / the walk's `connected` rows carry `_from`/`_to` — *"the traversed edge's two endpoint
  ids, in the edge's own order"* (`tortoise/navigation.py`, `#14852`) — and `readback.json` carries both on all
  **150** connected rows, against **0 of 229** at the bundle root. ⛔ **This is why the two bundles differ:**
  `#14852` is an ancestor of the measured head `e04e89e8` and is **not** an ancestor of `31a320e392`. Not
  needed for these five anyway (T5 grades endpoints; the predicate axis is D6).
- **D2 — the typed full scan does not enumerate Events** (`coverage.unresolved.event = 25` of 25). T1's Event
  counts therefore come from the graph's own taxonomy, and no Event can be an orphan under T3's population.
- **D3 — the bare kind still zeroes.** Unchanged from the earlier bundles.
- **D6 — the predicate axis is not graded** (prose vs ontology names). Reported: 0 of 25 sampled rows carry
  their predicate's wording in a co-stated document.
- **D7 — "one thing, two sources" cannot be asked.** The `sources` door answers per-Source point counts, not
  point→Source links. T2's second target is therefore ungraded, not passed.
- **D8 — three Point totals for one pass-2 window** (§3), as `tests.T1.point_totals_do_not_reconcile` names
  them: `taxonomy_point_delta` **137**, `pointkinds_delta` **115**, `receipt_reported_points` **58**. The first
  two **agree** once operator Points are counted — `taxonomy.Point` counts every `:Point`, `structure.total`
  (which `pointkinds` sums to) counts only the non-operator ones, so **299 = 247 + 52** and **137 = 115 + 22**
  (`operators` 30 → 52). Unreconciled is the receipt against the graph, not the graph against itself. The
  `points[]` row count **63** is a fourth, receipt-internal figure and not one of the three. It is also why no
  section claims a **per-Point**
  event re-mint: the graph's `pointkinds` count is visible, the event-kind Points themselves are not (§3.3).
- **D9 — T3 grades ENTITIES, so the orphan share of POINTS is unmeasured.** 299 Points end up in a graph whose
  typed full scan resolves **24** entities, and T3's population is the 24 (`t1-t5-score.json →
  tests.T3.population.note`). ⛔ That note reads "recorded as a gap (REPORT §8)", which is **the bundle root's
  numbering** — `docs/evidence/14691-noise-validation/REPORT.md` §8 is "Gaps — what this bundle does NOT
  measure", and its item 2 is exactly this gap — so the string is correct, not stale: it is the same shared
  string in all five committed `t1-t5-score.json` files (`score_t1_t5.py` emits it), and in *this* report the
  gap list is §9. Do not re-point it: patching it to say §9 would break the root bundle, whose §9 is "What a
  fix has to act on". The Point layer is where T1 fails worst, so this is the largest unmeasured axis in the
  bundle, not a footnote.
- **NEW · the decision has no door.** Nothing in `graph_overview` / `search_knowledge` / `get_entity` /
  `explore_connections` answers *"what was decided, and why"* for a decision that is not a `core:decision`
  entity — which is every decision this run found. The decision sentences are findable as text and carry no
  structure. Recorded as a gap; ⛔ not filed as a new issue (this issue's own instruction).

## 10. What this does NOT establish

1. **Anything attributable to a commit.** One run per side, and the same six documents produce
   `Point 134 / 125 / 140 / 150 / 162` on a *first* ingestion across the five committed samples. Extraction
   variance is large, T4 flips on a single mint, and T5 flips on a single sampled row. **No difference in the five
   tests' numbers is attributed to `#15452`/`#15453`, the consolidation, or any other change** — the run
   measures the head, it does not compare heads. ⚠️ One statement in this record *does* compare two bundles and
   name a cause: **D10** (§9), where the direction payload's presence here and absence at the bundle root is
   settled by **git ancestry** (`#14852` is an ancestor of `e04e89e8`, not of `31a320e392`), not by measurement —
   it is the existence of a payload field, it moves no verdict, and it is not a claim about extraction quality.
2. **That T5's 0-invented result generalises.** 25 rows, one graph, one run.
3. **Behaviour or cost on a production-sized graph.** This graph holds 299 Points at the end.
4. **The point-leg budget alternative.** `queries_run` hits the ceiling (15) in all 12 captures; budgeting the
   point leg first is a product trade (it starves object/event recall) and is not measured here.
5. **The split between the two stated causes of the un-run identity lookup** (§3.2): the shared budget and
   S4-added candidates having no derived query. This run sizes the first (15 in every capture) and does not
   join either to the 37/37.

## 11. Reproducing

Same recipe as the bundle root, `clean-c70009db/REPORT.md` §7, with both overrides:

```bash
uri="$(uv run python tools/test_lane.py uri)" || exit 1
eval "$uri"                                       # sets TORTOISE_DB_URI
export TORTOISE_GRAPH='xv14691_e04e89e8'          # a NEW empty graph
export TORTOISE_OUT="$(git rev-parse --show-toplevel)/docs/evidence/14691-noise-validation/clean-e04e89e8/out"
export DEEPSEEK_API_KEY='…'                       # ingest only
B=docs/evidence/14691-noise-validation
./$B/run.sh "$B/run_ingest.py"      # 12 captures, 46 calls, $0.0325
./$B/run.sh "$B/run_readback.py"    # no model call
./$B/run.sh "$B/score_t1_t5.py"     # no graph, no network
```

`run_readback.py` refuses when the receipt names a different graph **or db**, and `score_t1_t5.py` refuses when
`readback.json` and `ingest-receipt.json` disagree — both arms verified in `clean-c70009db/REPORT.md` §7.
⛔ `readback.json` carries `probe_sha256`; if `run_readback.py` is edited, regenerate it in the same commit.

⚠️ `tests/test_14691_noise_evidence.py` pins the **bundle root's** artifacts and report (the `31a320e392` run).
It does not read this directory, so its green is evidence about that run and **not** about any number above.
Every figure here is checked against the artifacts in §2 and nowhere else.
