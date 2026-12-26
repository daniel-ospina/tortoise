---
title: "Tortoise — Ontology Changelog"
type: engineering
domain: platform
doc_status: live
created: 2026-10-15
subjects.team: epistemic-team
aboutSubjects: epistemic-team
aboutObjects: ONTOLOGY.md, canonical ontology, model versions
---

# Tortoise — Ontology Changelog

> **What this is.** The record of *what changed in `ONTOLOGY.md`, and why* — one
> entry per model change, newest first. It is implementation and change history:
> version numbers, the issue that drove each change, and the reasoning.
>
> **What `ONTOLOGY.md` is.** The model we want — the specification. It states the
> shape the system is being brought to, and it does not carry a status report.
> When you need to know *whether something is built* rather than *what it should
> be*, this file is where that history lives; the code and its tests are where
> the current truth lives.
>
> **Moved out of `ONTOLOGY.md` on 2026-10-15.** Owner approval of the exact diff is
> tracked at **#8745** (`ONTOLOGY.md` carries a CRITICAL RULE: no modification
> without Daniel Ospina's explicit approval). The two *architecture* documents'
> parallel move is the one authorised by **#8542**. The ontology carried
> this block inline — 730 lines, 37% of the file — against its own header, which
> declares it is *"not a status report on what is built."* The entries are moved
> verbatim; nothing is deleted.

**CRITICAL RULE: no modification to this file is allowed without explicit approval of the exact changes by Daniel Ospina.**

---

> **Changelog v3.53 (2026-12-26 — `marketing:talkingPoint` pack point kind, `D4` two-tier boundary, `D6` seed fixture — #17449):**
>
> **Owner approval of the exact changes:** issued under #17449 (W5), honoring concluded decisions `D4` (`1a2b04922d8`, two-tier memory) and `D6` (`1a2b0492cf6`, seed 8–12 initial Talking Points).
>
> **What the model now says:** `packs/marketing/manifest.yaml` declares `marketing:talkingPoint` in `core:pointTypes` under SKOS `BROADER core:statement`, with `supports` / `refutes` epistemic relations (self and to `product-strategy:valueProposition`). §5 records the pack point-kind mechanism and the **OVERRIDES** line for the literal marketing-pack durability wording: raw daily post bodies, raw reply text, and bulk competitor scrapes stay outside Tortoise in DMeer Tier-1 SQLite (`D4`), while Tortoise stores only distilled talking points, edit-drift telemetry, and aggregate metric snapshots via the vendor-agnostic `dmeer.outcome_sink.v1` contract and serves the portfolio through `tortoise.talking_points.v1`.

---

> **Changelog v3.52 (2026-12-26 — #3644: the Object/Subject valid-time window closes on supersession):**
>
> **Owner approval of the exact changes:** issue **#3644** (owner-authored) states the
> acceptance verbatim — *"Supersession on Object sets `validTo` (contiguous with the
> successor) **and** `supersededAt`, and leaves `expiredAt` alone"* and *"`docs/ONTOLOGY.md`
> §4.7's matrix flips ❌ → ✅ per type as each lands"*. This entry records that flip for
> the Object and Subject window rows; no model concept changed.
>
> **What changed (build status only, in §4.7's matrix):** the Object and Subject
> valid-**end** cells move ❌ → ✅ and the valid-**start** cells ❌ → ⚠️ (a caller-supplied
> start round-trips; an undated write stamps none, so absent is an open start).
> Supersession on an Object or Subject now writes the predecessor's `validTo` to the
> successor's valid-time start — its stored `validFrom` when orderable, else its
> `createdAt`, else `now` — through the Point lane's contiguity and inversion guards
> (a successor start strictly before the predecessor's own `validFrom` is refused
> before any mutation), in the same journaled write as `supersededAt`. `expiredAt` is
> left alone and stays ❌ — it awaits the removal path. Both the SDK family door
> (`supersede_knowledge`) and the capture/commit supersession lane (`commit_ops`, with
> `valid_to` on the `ObjectSuperseded` record) set it, and replay reproduces it.

---

> **Changelog v3.51 (2026-12-22 — canonical 3-axis decision constraints in §4.5, resolving the `concluded`/`superseded` contradiction — #17093):**
>
> **Owner approval of the exact changes:** Approved by Daniel Ospina on **2026-12-22** (relayed on `#17093`).
>
> **What the model now says:** §4.5 states the decision lifecycle through its three independent axes (**extent** `startedAt`/`endedAt`, **record status** `status`, and **selection** `selectedIn`) and three invariants instead of a five-row state table whose prose contradicted its own `concluded` row and `tortoise/live.py`. Drops the ambiguous "finished" vs "concluded" prose labels, drops the legacy all-absent parenthetical from §4.5, updates the §5 pointer, and leaves operator-promotion endpoint gating in `docs/architecture/STORAGE-ARCHITECTURE.md` where it is already recorded.

---

> **Changelog v3.50 (2026-12-22 — `serves` one-way `coherence` (`->`) while preserving `realises` as purely structural (`—`) — #16956, decision D3.3b-A):**
>
> **Owner approval of the exact changes:** Approved by Daniel Ospina on **2026-12-22** (concluded `live-v4` decision `1a29619aac7-5bc996aeac19`, selected option `D3.3b-A` `1a2961a8b12-c4f982dc0bed`, 96.3% scenario confidence; relayed on `#16956#issuecomment-7960799336`; exact `v3.50` diff approved 2026-12-22).
>
> **What the model now says:**
>
> 1. **`serves` (`provider -> consumer`) carries one-way `coherence` (`->`)** — neutral at default `50%` or above, pulling the consumer down when the provider drops below `50%`. Resolves the §8 one-fact, one-edge contradiction with `dependsOn` (`coherence <-`), where stating `"Y serves X"` refused inverse `"X dependsOn Y"` while silently stripping downside propagation. Supersedes the `serves` structural-only clause of `#15642` and the `serves` half of `D3.3-A`.
> 2. **`realises` (`concrete -> capability/requirement`) stays purely structural (`—`, `->`)** — a standing capability outlives and permits multiple swappable implementations without false per-edge AND-drag (aligned with ArchiMate 3.2 `Serving` vs. `Realization` separation).
> 3. **Follow-up code alignment (PR 2):** teaching the pack/relation write path to mint mitigable `coherence` operators for `serves`, `dependsOn`, and `hasPart`, allowing epistemically neutral pack rows (`realises`, `ownedBy`, `related`, etc.) to omit a fake `mechanism: IMPL`, and fixing `#16833` (`link_entities` upper-casing `'coherence'`).

---

> **Changelog v3.49 (2026-12-19 — Track C ontology spec: governance `enforcement` + feasibility gate, planning horizons, lean Core + composable Domain Packs, and `core:user` deprecation with 3-level external System-of-Record abstraction boundary — #16869, #16870, #16871, #16895):**
>
> **Owner approval of the exact changes:** Approved by Daniel Ospina on **2026-12-19** (delegated final `core:user` deprecation & sales/marketing ops System-of-Record abstraction ruling to `tortoise decide` on `live-v4` — concluded decision `1a28e893245-9f5786e1b52e`, Option B at 82.4% — and authorized advancing all Track C ontology updates).
>
> **What the model now says (four concluded live-v4 decisions):**
>
> 1. **Track C1 — Hard constraints vs. soft preferences (`#16869`, live decision `1a28c37ca46-c0db31937437`, 80.8%).** Adds the orthogonal instance property `enforcement: "hard" | "soft"` (default `"soft"`) on existing governance kinds `core:rule`, `core:standard`, `core:agreement`, and `product-strategy:requirement` — zero new Core entity kind. Documents the deterministic pre-ranking feasibility gate in `tortoise_rank_options` (SDK `_rank_options`): hard constraints disqualify violating candidates before probabilistic belief ranking, and disqualified candidates are surfaced transparently under `infeasible` / `violated_constraints` with links to blocking constraint nodes and reversible waivers (`decision` + `approvedBy`). Aligned with OMG BMM, SBVR Enforcement Levels, W3C ODRL (`Prohibition`/`Duty`), LegalRuleML, Palantir Foundry Submission Criteria, SHACL, and ASPIC+ (§5, §12).
> 2. **Track C2-A3 — Planning horizons (`#16870`, live decision `1a28c4255dc-ad77433cea97`, 82.6%).** Core retains canonical valid-time intervals (`validFrom`/`validTo`, §4.7); institutional planning containers (`product-strategy:planningCycle`, mirroring `pm:sprint`) live in Domain Packs. Entities linked to a `product-strategy:planningCycle` inherit its `[validFrom, validTo]` by default unless explicitly overridden; out-of-bounds overrides emit a non-blocking temporal drift advisory. Boundary semantics remain owned by `#7818`. Aligned with OWL-Time `ProperInterval`, DOLCE DnS `Plan`/`Situation`, `gist:TimeInterval`, and BFO temporal regions (§4.7, §12).
> 3. **Track C #3/#4 — Lean Core + composable Domain Packs (`#16871`, live decision `1a28c82bc21-7db02a0aa44d`, 82.6%).** Preserves `core:budget` in Core (`core:objectTypes`); promotes `core:risk` directly under `core:Object` with `dev:risk` as a backward-compatible read alias (`altLabels`), mirroring `core:rule`/`agent-ops:rule`; documents composable Domain Pack placement via Core SKOS `broader` interfaces — `finance:revenueStream` (`broader: core:Object`, wired `measuredBy -> core:indicator` and `hasTarget -> core:target`), `gtm:deal` (`broader: core:agreement`, Relator binding Customer + Organization + Product + Commitments), and `gtm:icp` (`broader: product-strategy:customerSegment`). Aligned with Semantic Arts `gist`, Palantir Interfaces, ArchiMate, and OntoUML Relators (§5, §6, §12).
> 4. **`core:user` deprecation & 3-level external System-of-Record abstraction boundary (`#16895`, live decision `1a28e893245-9f5786e1b52e`, 82.4%).** Marks `core:user` as `status: deprecated` in `core:objectTypes` (mirroring `core:tag` — excluded from active extraction menus while stored historical `user` nodes remain readable and `uses` → `access(read)` stays intact) and codifies the 3-level abstraction boundary for mapping sales/marketing operations external Systems of Record (`#16632` `externalIds`, `#16682` Dual-Layer Canonical External Systems of Record): (1) market/demand groupings (`product-strategy:customerSegment`, `gtm:icp`, `marketing:audience`) at Spine, (2) commercial accounts (`product-strategy:customer`), deals (`gtm:deal`), and epistemically material named stakeholders (`core:naturalPerson` / `core:role`) linked via `externalIds`, and (3) bulk individual end-users/leads/contacts kept in external Systems of Record and referenced via `:Source` provenance and `core:indicator` readings rather than materialized as individual graph nodes. Aligned with Semantic Arts `gist` Party-Role, OntoUML Rigid `«Kind»` vs. Anti-Rigid `«Role»`, and OMG Commons/FIBO PartyRole (§5, §12).

---

> **Changelog v3.48 (2026-12-16 — Compact Layer-2 Semantics: promote `authoredBy` & `participatesIn`, align `memberOf`/`hasMember` onto `hasPart`, and record `#15664` kind-identity rule — `#14936`, `#15664`):**
>
> **Owner approval of the exact changes:** Decision 1 (Option A — compact core `SEMANTICS_VALUES`) was approved by Daniel Ospina on **2026-12-16** and relayed onto `#14936` (`comment-7787853059`). The kind-identity rule was ruled by Daniel Ospina on **2026-12-09** and recorded on `#15664`.
>
> **What changed in `ONTOLOGY.md` (and what it overrides):**
>
> - **§8 Layer-2 Semantics (`#14936`):** Promoted only the two genuine non-overlapping gaps — `authoredBy` (`—`, `->`, `Entity -> Subject`) and `participatesIn` (`—`, `->`, `Subject -> Event`) — into `SEMANTICS_VALUES` (`16 → 18` values), `SEMANTICS_DIRECTIONS`, `SEMANTICS_DESCRIPTIONS`, `OUTPUT_CONTRACT`, and §8. Both are structural and mechanism-free, mirroring `ownedBy`/`managedBy`.
> - **§3.6 / §3.7 / §8 Organisational Membership (`#14936`):** **OVERRIDES** prior `ONTOLOGY.md` §3.6 standalone `memberOf` / `hasMember` split — folds organisational membership onto canonical `hasPart` containment/composition with explicit direction (`group -[:hasPart]-> member`) rather than expanding core Layer-2 vocabulary with structural synonyms. Both doors (`extractor_v2._assemble_relations` and `relation_write.plan_relation_edges`) normalise `memberOf` (reversing `member -> group` onto `group -[:hasPart]-> member`) and `hasMember` (`group -> member` directly onto `group -[:hasPart]-> member`), preserving `stated_predicate` on receipts and folding duplicates onto one edge. `uses` continues to alias onto `access(read)` (`#15674` / `#16445`).
> - **§7 Kind Identity Rule (`#15664`, owner ruling 2026-12-09):** Recorded the canonical kind-identity rule in `docs/ONTOLOGY.md` §7: same definition collapses into one kind (one name survives, the other becomes an alias/`equivalentTo` folded out of the extractor menu); different definitions stay separate even when bare names match (e.g., `dev:issue` vs `pm:issue`). Completes `#15664`'s remaining documentation deliverable alongside the committed inventory (`docs/evidence/14936/kind-identity-inventory.md`) and guard (`tests/test_15664_kind_identity.py`).

---

> **Changelog v3.47 (2026-12-16 — Holistic Epistemic Properties P1–P16: symmetric support/attack, neutral-at-50% dependency, cancelling relevance modifiers, universal 50% unsourced default, and retrieval conflict visibility — #16507, #16525, #15638, #12067, #15195):**
>
> **Owner approval of the exact changes:** Properties `P1`–`P16` (including `P13a–d`) and the black-box contract test suite were approved by Daniel Ospina on **2026-12-16** and relayed onto `#16507` (`comment-7778781489`), `#16525` (`comment-7778782147`), `#15638` (`comment-7778782815`), `#15195` (`comment-7778783476`), and `#12067` (`comment-7778784302`). The canonical terminology rename from "mitigation" to **relevance modifier** and the exact `docs/ONTOLOGY.md` + `docs/ONTOLOGY-CHANGELOG.md` v3.47 text are recorded as owner-approved on `#16534` (2026-12-16) and pinned by the black-box behavioral test suite `tests/test_epistemic_properties.py`.
>
> **What changed in `ONTOLOGY.md` (and what it overrides):**
>
> - **§8 Support & Attack (`#16507`, `#12067`):** **OVERRIDES** `#855` (`NAND_BASE_WEIGHT = 8.0`, `IMPL`-only fading boost, difference coupling) and the earlier `#12067` prose (*"Support can lower, and that is not a bug"*). Support (`IMPL`) now only lifts (disproven support removes its lift and never lowers below baseline) and is the exact symmetric dual of Attack (`NAND`) so equal pro and con cancel cleanly.
> - **§8 Dependency / Coherence, `hasPart`, `dependsOn`, and Pair Coexistence (`#12067`, `#15195`):** **OVERRIDES** the `50%`-penalising coherence rule, the `IMPL` carriage on `hasPart`/`dependsOn`, the inverted `->` direction on `dependsOn`, and the blanket refusal of Support + Dependency on one pair. Default `50%` dependencies are neutral (no documentation penalty); one-way `hasPart`/`dependsOn` flow requirement → dependent (`<-`) and only drag down below `50%`; two-way `coherence` (`<->`) models mutual dependency converging from `50% ↔ 50%`; Support and Dependency may coexist on a pair with independent relevance modifiers (Support + Attack stays refused).
> - **§2 & §3.9 Relevance Modifiers (`#15638`, `#14936`):** Adopts **relevance modifier** as the canonical bidirectional term (replacing downward-biased "mitigation" in ontology prose while retaining `mitigated_by` as storage carrier). **OVERRIDES** the 2026-12-09 non-cancelling `max |ln m|` down-tie-break stacking rule and the `0.5` confidence cap (`ε = clamp(2 × confidence, 0, 1)`). Operators allow multiple distinct relevance modifiers; equal opposing relevance modifiers cancel cleanly to `1.0×` with bounded same-side stacking; confidence scales smoothly across `[0, 1]`.
> - **§5 Universal `50%` Default (`#16525`, `#16505`):** **OVERRIDES** `#2199` (`DECIDE_PART_KINDS` and `mitigate_operator` 75% defaults) and `#398` (2026-10-12 `AUTHOR_ASSERTION_WEAK_PC = 0.1` 52.4% unsourced-author bump). All unsourced claims, entities, decision options, and relevance modifiers start at exact `50%`; `T0–T4` stays strictly for real `:Source` nodes.
> - **§10.5 Retrieval Visibility (`#16507`):** Contestedness distinguishes fresh `50%` ignorance from active opposing debate and is surfaced explicitly on retrieval / `why` outputs.

---

> **Changelog v3.46 (2026-12-16 — Unified SKOS Taxonomy: `ConceptScheme`, `Concept`, Topic Concepts, Six Core Type Schemes, Pack Manifest Migration — #15705 / #15781 / #15782 / #15783 / #15784):**
>
> **Owner approval of the exact changes:** Explicitly approved by Daniel Ospina (PR `#16187` merged **2026-12-16**, confirmed **2026-12-17**) and relayed onto **#15784** as comment `7824161491`.
>
> **What the model now says.**
>
> 1. **SKOS Taxonomy Carriers (§1, §3.2, §4.9, §12):** `ConceptScheme` (`id`, `slug`, `role`: `kind` | `topic`, `governanceMode`: `open` | `governed` | `locked`, `title`, `description`) and `Concept` (`id`, `schemeId`, `slug`, `prefLabel`, `altLabels`, `definition`, `scopeNote`, `status` + `supersededBy`, `origin`, `behavior`) carry all entity/document kind taxonomies and topic tag taxonomies as first-class graph nodes. Entities and sources carry `kindConceptId` (`genreConceptId` on documents) paired with `HAS_KIND` (`HAS_GENRE`), and entities link to `topic`-role Concepts via `TAGGED`. All SKOS taxonomy edges (`BROADER`, `RELATED`, `EXACT_MATCH`, `HAS_KIND`, `HAS_GENRE`, `TAGGED`) are **strictly EP-inert** (§8).
> 2. **Six Governed Core Type Schemes & Hierarchy Consolidation (§5, §6, §7):** All core kinds and pack extensions compile into `core:objectTypes`, `core:subjectTypes`, `core:pointTypes`, `core:eventTypes`, `core:sourceTypes`, and `core:documentGenres` with deterministic `cpt_<sha256[:16]>` IDs: `dev:bug`/`dev:technicalDebt`/`product-strategy:customerProblem` under `core:Problem`; `dev:incident`/`dev:risk`/`product-strategy:feature`/`product-strategy:requirement` directly under `core:Object`; `venture:condition` under `product-strategy:requirement`; `product-strategy:customer`/`product-strategy:competitor` in `core:subjectTypes` under `core:Subject`; `marketing:audience` `RELATED` `product-strategy:customerSegment`; `core:rule` directly under `core:Object` `RELATED` `core:standard`; `dev:issue` `EXACT_MATCH` `pm:issue`; rootless top-level `core:documentGenres` vs anchored `core:spec`/`core:research`/`core:brief` subtypes; `core:statement` as the sole live `core:pointTypes` extraction concept (legacy point kinds and `core:tag` marked `deprecated`).
> 3. **Unified Pack Manifest Format (§9):** Shipped packs declare `ontology.concepts` directly (`scheme`, `schemeRole`, `prefLabel`, `altLabels`, `definition`, `scopeNote`, `broader`, `related`, `exactMatch`, `behavior`); legacy spelling aliases (`agent-ops:rule`, `dev:requirement`, `dev:deployment`, `product-strategy:architecture`/`architecture`) live declaratively in SKOS `altLabels` rather than hardcoded `LEGACY_KIND_ALIASES` read hacks. Legacy YAML manifests remain supported with a deprecation warning for backup/restore compatibility.

---

> **Changelog v3.45 (2026-12-12 — promote `rule` to `core:rule`, retire `agent-ops:rule` — #14936, comment `7661882675`):**
>
> **Owner approval of the exact changes:** Decision 1 **Option 1** was approved by Daniel Ospina on
> **2026-12-12** (*"good"* + *"option 1"*) and relayed onto **#14936** as comment `7661882675`. That
> comment is the decision and carries the approved kind description verbatim; this entry is the build
> record, the §5 hunk is that text wrapped, and citing the comment is what lets a reader resolve the
> approval rather than being told it is the text itself.
>
> **What the model now says.** `rule` is a core Object kind (§5) and a core `Object` subclass (§6):
> *"an atomic, durable operational directive or invariant governing how people, teams, or systems act
> (distinct from `core:standard`, which is a formalized specification or benchmark). Encompasses
> principles and actionable policy clauses."* It is deliberately distinct from the three neighbours it
> is most often confused with: `core:standard` (a formalized consensus specification or benchmark),
> `policy` (a compound governance umbrella, not an atomic kind), `directive` (the abstract super-class),
> and `norm` (an academic/legal social regularity). §8's negative-boundary row already sends `principle`
> here; this promotion makes that row reachable from a core vocabulary that a pack need not install.
>
> **Why it is a promotion, and why the term.** The convergence survey of enterprise ontology
> vocabularies — `OMG BMM` and `OMG SBVR` (`Business Rule`), `W3C ODRL` (`Rule`), `BFO/IAO/CCO`
> (`Action Regulation`), `TOVE`, and `FIBO` — names `rule` as the standard term for an atomic, testable
> operational directive or structural invariant. It was previously reachable only as `agent-ops:rule`, a
> pack objectKind scoped to the agent-operations pack, so a business/operating-model source could not
> reach the kind at all without installing the agent pack — the same inversion #7860 removed for
> `indicator` and #15642 removed for `outcome`.
>
> **Why `agent-ops:rule` is retired rather than kept as a subclass.** A bare kind name belongs to exactly
> one canonical identity (`#2786`): a pack that **declares** a core-owned name is refused by the
> canonical-collision guard and the whole pack is dropped, and `store_as()` would otherwise resolve two
> claimants to one word by silent precedence. So `packs/agent-ops/manifest.yaml` drops `objectKinds:
> [rule]` and `kindDefs.rule`, and attaches its own lifecycle surface (`groundedIn`
> `core:rule → agent-ops:rationale`, the `ruleLifecycle` chain, the `ruleRevised` event kind, and
> `extraction.enforcement.kinds.rule: retry`) **directly onto `core:rule`**. An agent-specific rule links
> to an `agent` Subject instead of minting a duplicate kind.
>
> **Stored rows stay readable, and are never rewritten.** Nodes already written as `agent-ops:rule` are
> carried by `pack_registry.LEGACY_KIND_ALIASES` under both `rule` and `core:rule` (the #7848 / #15643
> precedent), so `expand_kind("rule")` and `expand_kind("core:rule")` both see them and no read path
> loses its population. This table is the READ path only; `migrate_kinds` remains an opt-in normaliser,
> never a read precondition (#6146).
>
> **Two surfaces moved WITH the kind, and they are not optional.**
>
> 1. *The near-miss rubric.* The pack's `kindDefs.rule.nearMisses: [standard]` was the deterministic
>    `rule`/`standard` discrimination, and it also gated the pack's
>    `extraction.enforcement.kinds.rule: retry`: `KindClassifier` reranks only on a DECLARED pair and
>    records `near_miss_retries` only on a rerank, so deleting the rubric without a new home would have
>    left the retry level **declared-but-inert**. The pair therefore lives in
>    `value_extractor.CORE_KIND_NEAR_MISSES` (`core:rule` ← `core:standard`) — the core-kind home a
>    pack-independent rubric needs, because a pack may not declare anything on a core kind (#2786).
> 2. *The pack's prompt surface.* `rule` was `agent-ops`' only `kindDef`, and a brief key is minted per
>    kindDef, so the pack now contributes no `pack_kinds` row. Its remaining extractor surfaces are the
>    core kind itself (always offered), its `kindDefs`-less declared event kind (`agent-ops:ruleRevised`,
>    synthesised into the classifier index), and `memory_granularity` + its chain. The compact-render
>    fallback was changed to match: "nothing matched" is now a statement about **namespaces**, not about
>    the selection set, or the six `agent-ops` trigger words (`policy`, `standing rule`, `protocol`, …)
>    would have widened to the whole catalog on exactly the corpus this promotion exists for.
>
> **SKOS note (owed to #15705 / #15781).** The target's `altLabel` synonyms are `policy`, `principle`,
> `guideline`, `directive`, `invariant` — recorded here so the SKOS phase that follows the #15781
> migration has the owned list rather than re-deriving it from the kind description.
>
> **Why the doc edit alone is not the change.** §5, `pack_registry.CANONICAL_OBJECT_KINDS`,
> `extractor_v2.CORE_OBJECT_KEYS` and `extractor._OBJECT_KIND_VOCAB` are held to a three-way diff, so the
> promotion lands in all four in one change; the §5 legacy-subset note moves 13 → 14 kinds and §6's Object
> row carries `rule`, so a lane reading either alone still discovers the kind.

---

> **Changelog v3.44 (2026-12-10 — canonical table-driven refactor + provenance/identity additions — #15733, #15700, #15707):**
>
> **What changed.** Refactored `docs/ONTOLOGY.md` into a lean, table-driven canonical model specification (`1,863 → ~993` lines): added `§3.3a` (edge/operator properties) and `§4.0` (common entity fields), moved historical decision rationales and dated status notes verbatim into the migrated section at the bottom of `docs/ONTOLOGY-CHANGELOG.md`, and moved projection/replay/writer wiring verbatim into `docs/architecture/STORAGE-ARCHITECTURE.md`.
>
> **Additive model updates (owner rulings, 2026-12-10):**
>
> 1. **`extractedFrom.quote` (§3.3a, #15700, Decision 4A):** Optional per-link supporting quote (`string ≤200`) stored on the `extractedFrom` edge (in Postgres `public.relation.quote`, never indexed in FalkorDB) when a Point is backed by multiple Sources whose wording differs from the Point's primary `quote` (§4.1).
> 2. **`Source → references → Subject` (§3.4, #15707, Decision 4C):** Widens `references` from `Event/Object/Source` to `Subject/Event/Object/Source`; `Subject`, `Object`, and `Event` links are reference links with no `sourceVersion` anchor.
> 3. **`Subject.externalIds` (§4.2, #15707, Decision 4C):** Optional external-identity reconciliation list `list[{provider, id, permanence}]` (`permanence` ∈ `{permanent, temporary}`) enabling IAM/IdP identity reconciliation (Entra, Okta, OIDC, GitHub/Slack, temporary session IDs) without minting synthetic Subjects for anonymous assertions.

---

> **Changelog v3.43 (2026-12-09 — `architecture` is replaced by `component` + `interface` — #15643):**
>
> **Owner ruling:** given 2026-12-09 and recorded verbatim on **#15643** (``### RULING`` comment). That
> issue is the decision; this entry is the build record, and the change is the PR that carries it.
> The ruling's two boundaries are quoted from it rather than paraphrased below, because they are what
> makes the two kinds usable and are the part a later reader is likeliest to soften.
>
> **What changed.** `product-strategy:architecture` is **retired as a kind**. Two kinds replace it, both
> declared by `product-strategy`:
>
> - **`component`** — *"a unit of functionality behind a well-defined interface; identity is its job and
>   its interface, never its packaging, size or class count. Polysemy pinned: we mean functionality
>   behind an interface, not a grouping bucket that organises features (a grouping is a relation, not a
>   kind)."* (C4's stated criterion — the only published identity test in the field — and unanimous
>   across ArchiMate, C4/Structurizr/IcePanel, LeanIX, Ardoq, Backstage and the ADL tradition.)
> - **`interface`** — *"the access-point sense: a part of a component that exposes services to consumers
>   and carries its own owner, type and specification. Not a peer of a component, not the UML contract
>   sense, not the reified connection sense."* It earns being an item only because facts attach to it
>   (owner/type/spec) — Ardoq's own test, and why C4 deliberately does **not** make it one. Identity is
>   *(owning component, published specification)*.
>
> **Why.** `architecture` was not a **sortal**: it answered neither *how many of these are there?* nor
> *is this the same one as before?*. Measured on a 45-row gold set it took 9 assignments plus 5 for
> `architectureDoc` — **14 of 45 (31 %)** — and those two supplied **11 of the 14** misses with a stated
> gold label, while the gold set never used `architecture` at all. Its declaration also contradicted
> itself: `subclassOf: Document` names an artifact while the description named *decisions*.
>
> **The four things that broke, and what was done** (the ruling requires all four; none is dangling):
> the `productDelivery` chain's **terminal step** is now `component` (in **both** of its homes — the pack
> manifest and the engine's canonical `CHAINS` table in `tortoise/extractor_v2.py`); the declared relation
> **`requirement —addresses→`** is re-pointed at `component`; the **`kindDef`** and the
> `subclassOf: architecture: Document` row are deleted with the kind; and rows already stored as
> `product-strategy:architecture` stay **readable** through `LEGACY_KIND_ALIASES` (the #7848 precedent) —
> **stored points are not rewritten**, and both stored spellings (bare and namespaced) answer as one kind.
>
> **`api` is a TYPE VALUE, never a second kind — and what that does and does not prevent.** `dev:api`
> stays **declared** (a stored row, `code`'s near-miss target and the `dev:api → dev:database` relation
> all name it), but it declares no `kindDef` — and the S2 PACK KINDS section and the LLM tail menu are
> compiled from `kindDefs` — so it is not offered there as a competing label. ⚠️ **Measured residual, so
> this is not read as a guarantee:** a declared kind WITHOUT a `kindDef` is still synthesized into the
> **classify-later kNN index** (`compile_kind_index_spec` → `dev:api` present, `section: "objects"`), so
> that leg can assign `api` while the write gate refuses the label. Declaring no `kindDef` narrows where
> `api` can be chosen; it does not close the classify-later path. That is tracked as **#15715**.
> `interface`'s protocol styles — `openapi | asyncapi | graphql | grpc` (Backstage's `kind: API` +
> `spec.type`) — are **documented, not declared as a pack key**. A
> `kindDefs.<kind>.typeValues` key was drafted for them and then **dropped**: it had no ENFORCING
> reader, so nothing could refuse an `interface` stored with a style outside the list, and no
> correct reader was available either. The classify-later index text is barred by
> `compile_kind_index_spec`'s #2818 rule (a declared value field is invisible there, because
> rendering it would rotate the npz cache key on every pack install); the extraction prompt could
> display the styles, but a display list still refuses nothing, and it is the surface the
> calibration runs measure (`calibration_harness._staged_pass1(probe_extractor.EXTRACTION_SYSTEM)`).
> A declaration nothing enforces is not an enforcement point, so the styles and the `api` type word
> are named there in the `interface` declaration's own `description` — which IS prompt text and
> does reach that surface: `_render_master_verbose` emits `- {kind} — {description}` into the S2/S4
> prompt, and `_build_extraction_system` renders the same `description` into `EXTRACTION_SYSTEM`.
> The touch is therefore deliberate, not a side effect to be counted as one correction: it is
> extractor-facing prose telling the model what a protocol style IS and that `api` is a type word,
> never a competing label — a new claim about the kind, made where the extractor reads it, and not
> review bookkeeping, which is what a `description` must never carry. (The oracle A/B below is a
> different instrument: `tools/kind_oracle.py` builds its own menu from `build_master_list()` and
> never reads the extraction prompt, so it is unaffected either way.) The DESIGN
> rationale — why no `typeValues` key, no enforcing reader yet — lives in the comment header beside
> the declaration, where it does not ship. The
> enforcing reader remains the write door, which is the open follow-up. The ruling itself
> does not need a key: what keeps `api` off the offered-label list is that `dev:api` declares no
> `kindDef`, and that is unchanged.
>
> **Two relation rows make the new kinds connectable**, in `#15642`'s vocabulary rather than a new one
> (the ruling's **process requirement (b)** — *"express the capability/component/interface links through
> the new vocabulary"* — with item 2's wording for the part-of relation):
> `component —realises→ capability` (the concrete thing realises the capability it embodies; direction
> `->`, which `SEMANTICS_DIRECTIONS` resolves) and `component —hasPart→ interface` (the ruling's own
> words — an interface is *a part of* a component, never a peer, so the whole→part row rather than
> `related`; `hasPart` resolves to `<->`, the shipped whole→part convention the `contains` row uses, so
> the two rows do NOT share a direction). ⚠️ The `realises` row named `feature` until **this change**
> re-pointed it; `main`'s `#15684` had made `capability` its own kind, which is what let the row name it.
> Process requirement (b) names the capability/component/interface links,
> so it now reaches the capability directly. Without them both kinds are island objects,
> and `tools/pack_relation_census.py` recorded `interface` as **dangling** — declared, and named as an
> endpoint by no relation or hierarchy. Declared relation population 43 → **45** — measured on the
> tree this lands into, where `main`'s `#15684` had already added `product-strategy:realises`
> (`feature → capability`) and moved the base from 42 to 43;
> `docs/evidence/11083/pack-relation-census.json` REGENERATED (never hand-edited): relations 43→45,
> declared 49→51, distinct_connections 45→47, writable 41→43, probe minted/deleted 80/80→81/81 with no
> leftovers, `--check` OK.
>
> **OVERRIDES:** the common catalogue practice of declaring the api/interface concept as its own
> **catalogue kind** beside the component kind (Backstage's `Component` + `API`, ArchiMate's `Application
> Component` + `Application Interface`) — here `interface` is the kind and `api` is a **type value** on it,
> because a second name for one concept is a coin flip the classifier cannot resolve (the menu rule
> recorded on #15664).
>
> **The re-measurement, and its framing — a CONTROLLED A/B at one commit.** The oracle arm (the GOLD
> sentence, no extraction) run twice **at the same head**, varying only whether
> `product-strategy:architecture` is on the menu:
>
> | arm | menu | kind matches | gated (A/B) |
> |---|---|---|---|
> | control — this head's menu **plus** `architecture` | 48 | 20/45 (44 %) | 15/25 (60 %) |
> | after — this head's menu, `component` + `interface` | 47 | **24/45 (53 %)** | **18/25 (72 %)** |
>
> 11 rows changed assignment and **6 flipped — 5 from miss to match, 1 the other way**. `architecture`
> took **8 of 45** assignments in the control and **every one was a miss**; with it gone, five of those
> eight went to `rule` — **four** of them to their own row's reference word (rows 13, 14, 18, 24). The
> fifth is row 15, whose reference word is `decision`: it went to `rule` too, so it is still a miss and is
> **not** counted as a recovery. ⛔ This is **agreement with a reference list
> whose column is literally headed "likely kind"**, never correctness (three of its labels are already
> overruled), and it does **not** support the general claim that a count-noun replacement improves kind
> accuracy: the 45 rows all come from a *process* plan, `component` was chosen once and `interface` never,
> and the arm where they have material (`S2`) was not run. It supports only the narrower claim the ruling
> makes — on this gold set, with this instrument, the retired label was a net loss. Full record, every
> changed row, and the residuals: `docs/evidence/14936/oracle-component-interface.md`.
>
> ⚠️ **A cross-commit version of this measurement was withdrawn, not quietly re-pointed.** It compared
> the committed baseline (`runs/kind-oracle.json`, menu 48) with a run at this branch's head and reported
> "20/45 → 20/45, the collapse relocated into `architectureDoc`". That reading was **falsified by review**
> and the review was right: `#15666` had already moved `documentKind`s out of the claim menu (#14964), so
> the comparison measured two variables and the "relocation" was a property of the old menu shape — at
> this head `architectureDoc` is not offered at all. The controlled arms are the record; the withdrawn
> reading is named here so nobody re-derives it from the baseline file.
>
> **What this does NOT decide.** (1) `architectureDoc` — the document-GENRE axis separation already shipped
> and is out of scope. (2) Anything on the `productDelivery` chain beyond its new terminal step. (3) A
> `subclassOf` for either new kind: no core kind is their genus, and `subclassOf` accepts only
> `CANONICAL_OBJECT_KINDS | CORE_ENTITY_TYPES`, so a pack kind can never be another pack kind's parent.
>
> ⚠️ **`architectureDoc` WAS edited, against the ruling's `⛔ Do not touch` boundary — stated here, and
> forced rather than chosen.** Its kindDef carried `nearMisses: [architecture]`, and `nearMisses` targets
> resolve at REGISTRY LOAD: an unresolved **bare** target is a typo on the declaring pack, and both of
> `dev`'s declared dependencies are loaded, so leaving it would have isolated the **whole `dev` pack**, not
> just that row (measured: `errors {'dev': ["kindDefs 'architectureDoc': nearMisses target 'architecture'
> does not resolve to any known kind (core or loaded pack)"]}`). The description and that one target are
> the entire edit —
> `architectureDoc` stays on the document-genre axis, which is what the ruling protects. Recorded on the
> ruling itself as well (#15643, comment `7570566341`) so the departure lives beside the boundary it
> departs from.
>
> **⚠️ One residual on stored data, stated rather than left to be discovered.** Stored
> `product-strategy:architecture` rows stay **readable**, but `extractor_v2._chain_positions` no longer has
> a position for that spelling, so the warn-only chain enforcer **neither flags nor rewires** a legacy row
> that violates `productDelivery` order (measured: the same reverse pair yields `1 note ['rewired']` for
> `component` and `0 notes` for the legacy spelling). ⚠️ **And NOTHING bounds it today**: `migrate_kinds`
> has no `architecture → product-strategy:component` row (`MIGRATIONS` is literal rows, and every existing
> row names a kind the packs still declare), so the residual does not expire when the opt-in normaliser is
> run — a permanent residual, not a bounded one. Adding that row is **owed** and is deliberately not done
> here: a normaliser row REWRITES stored points, which the ruling's item 5 forbids in this change. Giving
> the retired spelling a chain position instead would re-teach the chain the kind it retired, which is the
> ruling's opposite.
>
> **`docs/ONTOLOGY.md` is NOT touched — and ONE passage there does still name the retired kind.** Unlike
> v3.42 below, no `ONTOLOGY.md` passage declares it as a kind, but §8's "#15642 amendments" block uses it
> as an EXAMPLE at `docs/ONTOLOGY.md:1593-1595` — *"Without the narrowing it becomes the next
> `architecture`: the label the model reaches for because it is vague rather than because it is right."*
> That sentence is still true as history and reads as a live label; the one-line retirement note that
> would align it **waits on the owner's approval of the exact diff** (that file carries its own CRITICAL
> RULE), exactly as v3.42's two passages do. This entry is the record until then. ⚠️ An earlier revision
> of this paragraph claimed no passage named it at all; review falsified that, and the correction is here
> rather than in a comment, because a reader consults this entry to decide whether an edit is owed.
>
> **Changelog v3.42 (2026-12-09 — `risk` is an Object kind, not a Point — #15683):**
>
> **Owner ruling:** given 2026-12-09 and recorded on **#15683**. The ruling had no other home — it existed only
> in the implementation lane — so #15683 is the transcription and this entry is the build record; the change
> is PR **#15673**.
>
> **What changed.** `risk` moves from `pointKinds` to `objectKinds` in the dev pack, with `subclassOf: Problem`.
> Its definition becomes, the owner's words verbatim: *"An identified hazard, before it becomes an incident."* —
> deliberately **not** *"a problem that may occur"*, and deliberately with **no likelihood field**, because
> likelihood is the EP confidence the Point layer already carries and a property would duplicate it.
>
> **Why (and what it overrides).** The problem family's 2026-08-31 statement made `risk` the potential form of
> the family: a POINT (claim) that a problem may occur, superseded when the problem materialized. That shape
> cannot carry a hazard that is *managed* — a risk has a window and a status and can be realised into an
> incident, and its existence does not depend on whether the graph thinks it probable. As a point kind it was
> also **completely inert**: extraction's points section offers exactly one kind (`statement`), so nothing ever
> emitted `risk` and nothing read it. As an object kind it is **index-reachable**, i.e. classifiable and
> linkable (`ownedBy`, `causes` → incident, the requirement it threatens). It completes the family as real
> structure — `incident` = has occurred, `bug` = a defect in the code, `risk` = has not occurred yet — in place
> of the `(problem family)` prose parenthetical that pointed at the relationship from three descriptions.
>
> **OVERRIDES:** the `risk` sentence of `docs/ONTOLOGY.md`'s *"Problem family (2026-08-31)"* block
> (`:1097-1100`), which states
> *"`risk` is its potential form — a dev `risk` POINT (claim) that a problem may occur; when the problem
> materializes, the claim point is superseded/deprecated"* — `risk` is an Object whose lifecycle is carried by
> its Object status, and Point supersession cannot express a hazard that is realised into an incident.
>
> **Mechanically load-bearing.** `store_as` infers from point-kind membership first, so
> `store_as("risk")` goes **`"claim"` → `"entity"`**. Pinned both ways
> (`tests/test_pack_content_v3.py::test_problem_family_kind_axis` measures `technicalDebt` → `claim` beside
> `risk`/`bug` → `entity`, so the assertion is not constant).
>
> **The relation census moves with it.** `dev:risk` is now a *declared* Object kind, so
> `docs/evidence/11083/pack-relation-census.json` gains it in the census's `dangling` set: declared by the dev
> pack, and named as an endpoint by no declared relation or hierarchy — the same cell `competitor`,
> `customer`, `software` and the rest of the declared-but-unconnected kinds occupy. That is the honest reading
> and it is the substance of the move: `risk` is now classifiable and linkable **in principle**, and no pack
> yet declares the relation that links it (`ownedBy`, `causes` → incident, or the requirement it threatens).
> Choosing that relation is a separate decision and this entry does not make it. The artifact is regenerated
> with `--write-probe` — its `written` column reproduced exactly, so the H1 pin compares a live re-derivation
> rather than a hand edit.
>
> **`docs/ONTOLOGY.md` waits on the owner's approval of the exact diff** (that file's CRITICAL RULE), and two of
> its passages still teach the retired shape: `:1097-1100` above, and §9's manifest sample at **`:1586`**, whose
> `pointKinds: [technicalDebt, risk]` predates the move. The one sentence that would align each waits on that
> approval; this entry is the record until then.
>
> **What this does NOT decide.** (1) A retry policy for `risk`: `extraction.enforcement.kinds` gains no `risk`
> rule, so the default `warn` stands — the axis move is what makes a `risk: retry` rule *live* config rather
> than dead config, and choosing it is a separate decision. (2) The `(problem family)` parenthetical on the
> `bug`/`incident` descriptions: it is now the only place their *descriptions* point at the family (the
> `subclassOf` wiring is the structural statement, and it is untouched), and removing the parenthetical needs
> both descriptions rewritten with their own genus.
>
> **Pins that encoded the old shape, updated rather than worked around.** `tests/test_kind_index.py` and
> `tests/test_extractor_v2.py` used `dev:risk` as the *"a point-only kind stays ABSENT from the kind-index
> spec"* example; the absence example moves to `dev:technicalDebt` (still a point kind, so that half stays
> non-vacuous) and the promotion is pinned positively in `tests/test_kind_index.py`, following the both-ways
> pattern that file already uses for `bug` and `product-strategy:jobToBeDone` — the positive
> `dev:risk` pin in `tests/test_extractor_v2.py` is new there. In `tests/test_pack_content_v3.py`, `test_problem_family_subclass_wiring`
> gains `"risk": "Problem"` in the subclass map, and `test_problem_family_point_kinds` is renamed
> `test_problem_family_kind_axis`, where it asserts the axis plus `store_as` both ways — the two pins are in two
> tests, not one.
>
> **Changelog v3.41 (2026-12-08 — a decision's SELECTION is edges, not a field — #15195):**
>
> **Owner approval of the exact changes:** granted in session 2026-12-08 and recorded on **#15195**;
> the three edits were presented verbatim and approved as written before any code moved.
>
> **What changed.** The `outcome` property is removed from a decision `:Event`. A decision's
> **menu** is `(any entity)-[:consideredIn]->(:Event)` (unchanged, #15147 S4) and its **selection**
> is `(any entity)-[:selectedIn]->(:Event)` — one edge per chosen option, so zero and several are
> both ordinary. The state table now reads `(status, endedAt)` only, and its `selectedIn` column
> says what a selection may be. `decide_wiring.participation_roles` derives the three roles from
> those two edge sets plus `endedAt`.
>
> **Why (and what it overrides).** `outcome` was a single-valued string carrying THREE facts at
> once — whether the decision concluded, which option it chose, and the sentinel `"none"` for
> "concluded without choosing" — and it could not express a decision that ratified more than one
> option, which the product needs: `decide_wiring` would have labelled the second and third chosen
> options as **rejected**. Edges make each selection its own fact (auditable, retractable, any
> number), and "concluded without choosing" becomes zero edges rather than a stored sentinel.
>
> **OVERRIDES:** the #15147 S3 decision state table's `outcome` column and its
> *"a finished live decision MUST carry an outcome"* rule (`ONTOLOGY.md`, owner-approved 2026-12-04,
> comment `7396045737`) — a concluded decision is `endedAt` set and `live`, with the selection held
> by `selectedIn` edges; the per-decision outcome string cannot represent multi-selection, which the
> product requires.
>
> **Write-path consequences, all measured:** recording a selection CONCLUDES the decision (an unset
> `endedAt` is stamped with the current UTC time and the reply ECHOES it, per AX rule 1 — a
> supplied meaning is never silent); a caller-supplied `endedAt` wins; further selections on an
> already-concluded decision add to the selection without moving that date; a selection on a
> `deprecated` or `superseded` decision is REFUSED (reopening is a separate act); and a selection
> writes the `consideredIn` edge when it is missing, because a selected option was necessarily
> weighed. Records written with the old `outcome` field are not re-read: the ontology states the
> current model, and `graph-scripts/decide.py` gained a one-shot migration for the graphs that carry
> them.
>
> **Changelog v3.40 (2026-12-04 — an `:Event` carries a lifecycle, and the decision state table is the model — #15147):**
>
> **Owner approval of the exact changes:** the ruling is recorded on **#15147**, comment `7396045737`
> (*"Decision record — the two reversals this issue makes"*), written to be read where the work is done
> rather than only in a plan doc. It reverses two earlier owner-approved decisions; neither adoption is a
> lane's judgement, and the reason in each case is stated so a later reader can argue with it:
>
> **OVERRIDES:** the lifecycle model's *"an event has no lifecycle"*
> (`docs/plans/2026-11-15-state-lifecycle-and-pipelines.md` §2, §3, §8; **#11824**, owner-approved
> 2026-11-16, with #11825 / #12108) **and #13100 (S7)**, owner-approved 2026-11-17, **and this document's
> §4.5** — because a deliberation is **one record whose pre-open, open, concluded and called-off states must
> read through the same id**, and the shipped plan + event pair splits it at exactly the state that matters:
> #13100 routes a planned occurrence to a `core:plan` and then *creates a second object* when it happens, so
> the conclusion, the selection and the reasons land on a different id from the deliberation that produced
> them.
>
> **OVERRIDES:** the read rule *"a dated fact is corrected by a later fact, never by a status flip on an
> earlier one"*, applied without exception — **supersession** writes the word (and `endedAt`, if it had not
> ended) on the EARLIER event, because a replaced decision must be findable **as replaced**, and a later
> reader cannot tell a superseded decision from a current one otherwise.
>
> **What the model now says.** §4.5 declares the Event `status` field (the closed four words of
> §4.1/§4.2/§4.3) and the `outcome` field, and states the **decision state table**: `planned` = no `endedAt`,
> no `outcome`, `draft`; `open` = no `endedAt`, no `outcome`, `live`; `concluded` = `endedAt` set with an
> option id **or the literal `none`** as `outcome`, word `live` (or `superseded` once replaced); `called off`
> = `endedAt` set, no `outcome`, word `deprecated`; `replaced before concluding` = `endedAt` set, no
> `outcome`, word `superseded`. Any other combination is **refused at the write door**
> (`lifecycle_vocabulary.read_decision_state`), not classified. `none` is a VALUE — concluded without
> choosing anything — never an absence, so "did it conclude?" never reads a missing field.
>
> **What was wrong.** The Event was the one knowledge kind the lifecycle vocabulary could not describe. The
> refusal was enforced at every door that imports `refuse_event_lifecycle_state`, so the state of a
> deliberation had to live on a *second* record, and two ids answered one question. The vocabulary itself
> never needed a fifth word: the four words already cover planned, open, concluded and called off.
>
> **What survives as a rule, not as a refusal.** A dated fact is corrected by a later fact; a revised
> decision is a NEW decision event, and a status word never edits what a past event recorded. And the
> residual the reversal must not lose: **the lifecycle word says whether the record is current, never that
> the occurrence did not happen** — a `deprecated` decision is still a dated fact about a deliberation that
> ended without a conclusion.
>
> > **A dated fact is corrected by a later fact, never by a status flip on an earlier one.** A revised
> > decision is a new decision event that supersedes the old one; a status word never edits what a past
> > event recorded.
>
> **What else moved, so a reader is not surprised.** `consistency._STATUS_COMPARED_LABELS` admits `Event`
> (the parity gate now compares the field), `search_engine._status_vocab_for` gained an `Event` arm with
> `_STATUS_FILTERED_LABELS`, and hiding an ended decision is a **call option** (a by-name read returns it
> unconditionally; a search returns it when the caller asks for ended records) rather than a field. The
> `eventStatus` ingest marker is untouched and still outside every comparison — it is not a lifecycle word.
> The reversal serves a decision model that is NOT in this document yet: options and ranking are #15147's
> later slices, and the design of record is
> `docs/plans/2026-12-03-decision-process-and-options.md` (commit `f315c6f421`).
>
> **Update, 2026-12-07 — the reversal's text is IN the document now.** It was applied by **#15515** (S11),
> three of the four hunks approved verbatim on **#15147** (Daniel, 2026-12-04, *"ok fine"*; comment `7402558083`,
> of the diff in comment `7397315645`). Slices `#15179` (S2+S3), `#15173` (S4), `#15150` (S5/S12) and `#15151`
> (S8) carry it in code; ranking (S8) is a read-only scenario, not model text here:
>
> - **§2 — the extractor emits an inventory of LAYERS, not a list of point kinds.** The sentence *"extraction emits
>   `statement` Points only, Event nodes, and lifecycle writes on Objects"* was scoped to point kinds but read as a
>   full inventory, and as one it was **false**: the extractor also writes Subjects, Objects and Sources. It now
>   names them: `statement` Points (the only point kind it writes), `:Event` nodes, `:Object` nodes
>   (`extractor_v2.CORE_OBJECT_KEYS`, including the commitment-state kinds), `:Subject` nodes
>   (`extractor_v2.SUBJECTS`), `:Source` nodes (a document is a `:Source`, §4.4), plus the lifecycle writes on
>   Objects.
> - **§5 Object Kind Vocabulary — the four `product-strategy` option/state kinds are objectKinds, declared by the
>   pack.** `useCase`, `userJourney`, `jobToBeDone`, `valueProposition` are states the business **has** and moves
>   through a lifecycle, not beliefs: they carry an Object `status` and derived confidence, never an
>   `ep_alpha`/`ep_beta` of their own. The block replaces *"pack-mapping item: promote to objectKinds (near-miss
>   convention until the pack amendment)"* — the amendment landed in the pack (`packs/product-strategy/manifest.yaml`,
>   `#15150`), and the declaration was owed here.
> - **§5 Event Kind Vocabulary — `decision` is a LIFECYCLE-BEARING event: the process, not the instant of choosing.**
>   It carries `startedAt`/`endedAt` and an `outcome` slot (the selected option's id, or the literal `none`), and its
>   `status` word is one of the four lifecycle words. The **five-row table** of legal `(endedAt, outcome, word)`
>   combinations is the authority (`lifecycle_vocabulary.decision_state_violation`, enforced at the write door by
>   `live.refuse_event_lifecycle_state`), and the **reads key on the FIELDS, never the word**: not finished =
>   `endedAt` absent; finished = `endedAt` set; concluded = set **and** an outcome recorded; ended without an
>   outcome = set and no outcome. The word cannot tell a concluded decision from an open one — both read `live`.
>   A decision's options are ordinary entities, never a kind, and the role one played **in this decision** is
>   per-decision, never a global flag on the entity.
>
> **What was deleted, and what replaced it.** §4.5's history block was replaced by the text stated plainly below; the §5
> rationale block and the §5 old-spelling paragraph deleted — see **#15147**. Concretely: §4.5's reversal
> narration and its bullet list are replaced by the model stated plainly — an `:Event` carries the lifecycle word
> like every knowledge kind (§4.1), what is specific to an event is its **extent** (`startedAt`/`endedAt`), and a
> `decision` additionally carries an `outcome` whose legal states are §5's table, plus the all-absent record a
> legacy write may still carry. Two bullets the deleted list also carried have no replacement in the model: that a
> status write is journalled and replays through the generic `SET n += $state` arm
> (`tortoise/projection/__init__.py`) and so survives `rebuild_all` — stated in `tortoise/live.py` — and that a
> read surface renders an unworded Event as `live` while `""` stays reserved for a layer with no `status` family
> (`status_as_reported`, `STATUS_CARRYING_EPISTEMIC_LABELS`, both in `tortoise/live.py`). §5's second rationale block
> (`The decision lifecycle is a departure from An Event is a dated fact`) restated the table above it; its two
> clauses the table does not state — a correction never rewrites the payload or `startedAt`, and a replacement
> writes the lifecycle word (and `endedAt` if unset) on the earlier decision — are restated in §4.5 and survive
> in `tortoise/live.py`, the second as the `OVERRIDES` line in the v3.40 entry above. The
> old-`pointKind`-spelling paragraph is gone too: those spellings existed only during internal dogfooding, so the
> write-side refusal lives in the code's own comment (`domain_loader._POINT_KINDS_REMOVED`); a stored legacy
> `pointKind` stays readable through its bare spelling (`read_filter_kinds`), and point→object **relocation is not
> implemented** — `migrate_kinds.py`'s notes defer it by name, and the issue they name (**#15336**) is closed. The
> options block's pointer to §5's Object Kind Vocabulary note was dropped — that note does not make the *reasons
> never hang off the decision* rule — leaving §2 as the citation. The §4.5 pointer hunk that the v3.40 approval
> covered was withheld rather than applied, because its premise (one declared exception) was reversed by #15179;
> the §4.5 text above is **#15527**'s text, not that approval's, and its exact text awaits the owner's
> word on **#15147**, comment `7504071576` (which supersedes `7500304936`, whose quoted text this head has moved past). Until an **approving** comment exists this entry records a
> **proposed** change: the text is in this document, but it is not owner-approved text.
>
> **Consequence a reader should not be surprised by.** §4.5 and §5 each carry the five-row table; they are the same
> model stated twice — §4.5 for the Event layer, §5 for the kind — and neither contradicts the other.

---

> **Changelog v3.39 (2026-12-03 — `indicator` joins the core Object vocabulary; the goal-measurement spine is declared):**
>
> **Owner approval of the exact changes:** §5's Object-kind block is the **exact diff the owner approved** on
> **#7860** — the comment `6150950606` titled *"DECISION (owner, 2026-10-13): promote `indicator` to a core
> Object kind — option (a)"* carries the §5 hunk verbatim, and the owner's own rule relayed as comment
> `6155086973` is that an **approved diff is the lane's to apply** (*"i alreayd aprpvoed that … what's the
> blocked?"*). The `dev` migration to `doraMetric: indicator` and the `measuredBy` / `hasTarget` predicates
> are **RULED as D1 and D7** in that issue's decision record, comment `6805995089`. Cite the comments: the
> approval is resolvable there, not in this text.
>
> **What the model now says.** `indicator` is a core Object kind (§5) and a core `Object` subclass (§6). It is
> the **definition** — what is measured, its unit, source, cadence and owner — and it carries **no pass/fail**:
> the reading is a separate append-only `:Event`, and the verdict belongs to the derived state. `metric` is
> **not** a kind (metric ≡ indicator). A domain pack's metric family is a **subclass** of it
> (`dev:doraMetric`), never a second kind for the same concept. `measuredBy` (goal → indicator) and
> `hasTarget` (goal → target, indicator → target) are **declared** predicates in §8.
>
> **What was wrong.** The kind existed **only** as a `packs/dev` objectKind scoped to DORA/DRIVE engineering
> metrics — it appeared **zero** times in `ONTOLOGY.md` (`grep -c -i '\bindicator\b'` → 0). A goal outside
> engineering therefore had no measurement surface at all without installing the engineering vocabulary, and
> `target` was a core kind that **no declared relation in any pack named as an endpoint** (the #11083 census's
> `dangling` list). Both are closed: a lane reading `ONTOLOGY.md` alone can now discover the kind, and the
> census's `dangling` list no longer carries `indicator` or `target`.
>
> **Why the doc edit alone is not the change.** `tests/test_pack_kinds.py::test_three_way_diff_empty` asserts
> `ontology == runtime == extractor`, so §5 cannot move before `pack_registry.CANONICAL_OBJECT_KINDS` and
> `extractor_v2.CORE_OBJECT_KEYS` follow; and a `dev` pack that **declared** the now-core name would be refused
> and DROPPED with the whole pack (the #2786 canonical-collision guard), taking `product-strategy`'s declared
> `depends_on: dev` with it. That is why the promotion, the two code sets and the `dev` subclass landed as one
> change rather than four.
>
> **What did NOT change, deliberately.** `direction of good` is still **not** stated on the indicator: the
> design of record's D2 (*"what is measured, its unit, direction of good, source, cadence"*) sits in tension
> with the same issue's Layer-1 prose (*"No evaluative orientation, no pass/fail … metric polarity belongs to
> the target"*) and its Layer 2 (`direction` a **target** field). Reconciling those is an owner call that this
> change does not pre-empt. The **`measurement`** Event kind — D9's ruling for the reading's `eventKind` — is
> also **not** added here: it belongs with the reading write door, and the comparator already finds readings
> through `(Event)-[:aboutObject]->(Object)` without it. And no stored confidence moves onto the indicator or
> target (#9063 untouched): a kind-space promotion is not a belief-model change.
>
> **Changelog v3.38 (2026-11-18 — `confidence` is EP's output, not an input; "Facts = confidence 1.0" withdrawn):**
>
> **Owner approval of the exact changes:** the owner ruled on **2026-11-18, in-session**, on the
> EP-across-entities audit (#13563), and the ruling is relayed onto **#11824** as comment `6993778525`:
> *"'Facts = confidence 1.0' (ONTOLOGY:105) is a stale sentence."* Citing the comment is what lets a
> reader resolve the approval instead of being told it is the text itself — the form the owner rejected
> for v3.36 (comment `6965147045`).
>
> **What was wrong.** §2's Principle ended with *"Facts = confidence 1.0."* The audit measured the opposite:
> an `:Object` created `confidence=1.0` is **served** at 1.0, **seeded** at `Beta(1,1)` = 0.5 (EP reads
> `coalesce(n.ep_alpha, 1.0)` / `ep_beta`, never `confidence`), and has its 1.0 **overwritten** by the run
> (`ep.py:632`, `:822`). `n.confidence` appears in `ep.py` only inside `SET` clauses.
>
> **The overlap that made the old sentence plausible.** `confidence` is EP's **output** and **ranking's
> input** (`ranking.py`: *"graph_boost for Points uses the persisted EP confidence"*). The loop looks closed
> and is not: a fact authored at 1.0 is *ranked* as if certain while *computed* from 0.5, and any authored
> value is silently erased by the next propagation.
>
> **What the model now says:** `confidence` is EP's output, not an input — EP seeds from its own priors and
> overwrites it every run, ranking reads the persisted value, and a caller who writes `confidence` asserts
> nothing about belief.
>
> **What did NOT change:** every other §2 statement, the §4 metadata rows (which already described
> `confidence` as the posterior mean — they were right, this sentence disagreed with them), and every
> stored value. Whether entity declared priors should exist at all is tracked by **no open issue** —
> the code cites #9063 (`sdk.py:646-647`), which *raised* this question, reserved it to the owner, and closed
> COMPLETED on 2026-10-20 **without deciding it**. Recorded here so silence is not read as a decision.
>
> **⚠️ CORRECTION APPENDED 2026-11-18 — #9063 did not close without this question; it closed without DECIDING it.**
> As merged (#13634), the paragraph above read *"the code cites #9063, which closed COMPLETED on 2026-10-20 and is
> about the calibration gate, not about entity declared priors."* That is false at the issue it cites: #9063's own
> section *"The decision this needs (owner-reserved, belief model)"* states the two answers to *which node kinds
> must carry a prior?*, and `sdk.py:646-647` says in the present tense that both are *"the SAME open question — which
> node kinds must carry a prior? — which #9063 reserves to the owner (belief model)"*. **What survives, and is the
> load-bearing half:** the question is tracked by **no open issue** — #9063 raised it, reserved it to the owner, and
> closed COMPLETED undecided — which is why silence must not be read as a decision.
>
> **Residue, named not absorbed:** the audit also measured that an ended node still **votes** when it is an
> operator *input* (`ep.py:2258` reads `status` + the `outdated` flag only, while the predicate it mirrors
> reads four conditions). That is a code defect, tracked by **#13450**; it is not a sentence to rewrite.
>
> **Changelog v3.37 (2026-11-17 — §5's vocabulary table states the model, not the code; the last six-word restatements go):**
>
> **Owner approval of the exact changes:** the owner approved the exact text on **2026-11-17, in-session**
> (*"good > easy"* — the structurally correct fix, not the smallest diff), and the approval is relayed onto
> **#11824** as comment `6970713492`, so a reader can resolve it instead of being told it is the text itself —
> the form the owner rejected for v3.36 (comment `6965147045`). The ruling these hunks apply is that issue's
> comment `6925010125`. The relay also names the three corrections recorded below, so the approval's scope
> is legible against the text actually shipped.
>
> **Why a second entry.** v3.36 fixed the §4 field tables but left two older restatements of the retired
> six-word vocabulary, deliberately: they fell outside the approved hunks. The owner has now approved
> fixing them, and the *shape* matters — the §5 table carried a `Write path` column, which is why it could
> go stale: it mixed the model (what a status means) with the implementation (which verb writes it), and
> the code's verbs are not yet the model's verbs. The build detail belongs in this changelog; the model
> belongs in the ontology.
>
> **What changed:**
>
> - **§5 *Point Status Vocabulary*** is now a **four-row model table** — `draft`, `live`, `deprecated`,
>   `superseded` — with the `Write path` column removed. `live` transitions to `deprecated`/`superseded`
>   (no longer `retracted`), a `deprecated` row is added (*ended, nothing replaced it*; `archived` is its
>   write-side synonym), and `superseded` keeps its successor obligation and its edge-disposition note.
> - A note beneath the table states that **`retracted`, `outdated` and `archived` are read-side legacy** —
>   **in this model** no verb produces them (the code is not yet aligned, and that divergence is named in the
>   same note: `retract_point` still writes `retracted`), every reader treats them as ended over stored rows
>   (#12855), and the `outdated` boolean remains a second, flag-based dead marker (#2498) that readers
>   **including EP's currency predicate** must go on honouring.
> - **One remaining §5 vocabulary restatement** — the problem-family note at `docs/ONTOLOGY.md:1044`
>   ("the claim point is superseded/retracted") — now reads `superseded/deprecated`. A one-word correction
>   inside the same section the table governs, not a new rule.
> - **§10.5's decision row** (`docs/ONTOLOGY.md:1665`, the "potentially invalidated" comparison) no longer
>   restates the six-word set; it names the four and marks the other three as read-side legacy. Its original
>   point — belief is measured by posterior variance, not by a status word — is unchanged.
>
> - **§5's `draft` row, `Transitions to` cell** — now `live`, `deprecated`, `superseded`. It read `live`
>   alone, which understated `_ALLOWED_TRANSITIONS` (`tortoise/sdk.py:4845`: a draft point can END before it
>   ever went live) and contradicted this release's own guard test. One cell, in the table this entry rewrites.
>
> **Corrected in review, after the approval was given** (each stated so the approval's scope is legible; the
> relay comment `6970713492` names all three):
>
> 1. §5's `draft` row, above — it understated the legal transitions by two edges.
> 2. This entry's own paraphrase of the legacy note — it said *"no verb produces them"* WITHOUT the
>    **in this model** qualifier, which asserted a false code fact and contradicted this entry's own
>    *"`retract_point` still writes `retracted`"* twenty lines later. The doc note was already scoped; only
>    its paraphrase here was not.
> 3. The legacy note and the pre-existing *"`challenged` is NOT a state"* blockquote are now **one**
>    blockquote (a line containing only `>` between them): two blockquotes separated by a blank line is
>    markdownlint **MD028**, which the required `docs` leg charged as new debt on this diff.
>
> **What did NOT change:** every §4 field row (v3.36 already settled them), the `challenged is NOT a state`
> note, the `Write path` facts themselves (unchanged; they are recorded in the code and in this file's own
> git history, not in the model), and every stored value. No claim is made here that the code already produces only the four words:
> `retract_point` still writes `retracted` by Cypher, tracked on #11824.
>
> **Residue this entry leaves:** none known in the vocabulary — the model now says four words everywhere it
> states the vocabulary, and the one place the code diverges from it (`retract_point` writing `retracted`) is
> named in the table's own note rather than left to be discovered. The open question is EP's *description* across entity kinds, which is being audited
> separately and will arrive as its own approval.
>
> **Changelog v3.36 (2026-11-17 — one four-word lifecycle vocabulary; `guideline` leaves `goalState`):**
>
> **Owner approval of the exact changes:** the ruling these hunks apply is on record on **#11824**,
> comment `6925010125`: *"archive and deprecate are synonyms, for write we should have either and then
> the guard auto-fixes to a single one"*. The owner approved the **exact text** of the six hunks on
> 2026-11-17, in-session, and the approval is relayed onto **#11824** as comment `6965147045`, so a
> reader can resolve it instead of being told it lives in a pane. The design the hunks implement is
> owner-approved and recorded: #12895 merged 2026-11-16, and #12954 carried its remaining rulings.
>
> **v3.36 lands this sentence in §4.3, and this is the sentence the file carries:**
>
> > **Core Object types accept `draft`, `live`, `deprecated`, `superseded` (#11824); an Object created
> > without a status stores none and reads as `live` (#9974 R1 — never a fabricated `live` write).
> > `superseded` means replaced: it names the successor; `deprecated` is ended with nothing replacing it
> > and needs no successor — `archived` is accepted as its synonym on write and stored as `deprecated`.
> > A journal rebuild is unchanged and still restores a supersession recorded without a successor.
> > `in_progress` and `completed` are **positions, not lifecycle words** — they become stages of the
> > kind's declared pipeline (`pipelineStageId`, #2792), and the built-in connector folds that write
> > them target those stages. `outdated` and `retracted` are not Object lifecycle words and are not
> > retained. Pack-declared kinds validate against their own declared words, which become their pipeline
> > stages rather than a wider status list (#11824).**
>
> Source: the approved target model, `docs/plans/2026-11-15-state-lifecycle-and-pipelines.md`, and the
> decisions recorded on **#11824**.
>
> **What changed in the model:**
>
> - **§4.1 Point and §4.3 Object `status`** now declare **one closed set of four** — `draft`, `live`,
>   `deprecated`, `superseded` — for every knowledge kind. `deprecated` is *ended, nothing replaced it*;
>   `superseded` is *ended, a replacement is named*. **`archived` is a write-side synonym of
>   `deprecated`** (the owner's ruling of 2026-11-16, relayed on #11824 as comment `6925010125`): accepted on write, stored as `deprecated`.
>   `retracted`, `outdated` and `archived` are **no longer lifecycle words** and survive only as read
>   deltas over stored rows (#12855); the model grants `retracted` no write-side synonym, and §4.2's
>   Subject guard is stated as refusing it — **that stated refusal is false of the shipped guard, and it
>   is named as a residue below rather than repeated here as fact.**
> - **§4.3 Object** additionally records that **`in_progress` and `completed` are positions, not
>   lifecycle words** — they become stages of the kind's declared pipeline (`pipelineStageId`, #2792) —
>   and that a pack's declared words become its pipeline stages rather than a wider status list.
> - **§4.2 Subject** states the same four words, with `archived` as a write-side synonym of `deprecated`.
> - **§4.1 and §4.3 `goalState`** drop **`guideline`**. The owner's #6792 form ruling is **not
>   withdrawn**; it is reassigned — directionality is a question about **priority**, not achievement,
>   and priority has no design yet. The same two rows record that the goal's two endings are the
>   lifecycle's endings on that axis (`abandoned` is `deprecated`; `superseded` is `superseded`), and
>   that a write whose ending disagrees with `status` is refused.
> - **§5's `goalState` blockquote** carries the dated status note recording the `guideline` removal and
>   where it went, following this file's convention of correcting an approved clause with a dated note
>   rather than rewriting it.
>
> **Three residues this edit leaves, named so the owner sees them rather than inheriting them silently:**
> §5's *Point Status Vocabulary* table and a §10.5 decision row (`docs/ONTOLOGY.md:1665`) still present the retired six words as the
> model vocabulary. They fall outside the six approved hunks, and the CRITICAL RULE at
> `docs/ONTOLOGY.md:41` forbids editing them without the owner's approval of that exact text, so
> they are left untouched here and apply only once that approval is given on #11824.
>
> The third is a **model-versus-code disagreement inside §4.2's row**, which says *"`retracted` is not
> among the §4.2 declared verbs and the write guard REFUSES it"*. The shipped guard does the opposite and
> treats `retracted` exactly as it treats `archived`: `lifecycle_vocabulary.LIFECYCLE_STATUS_SYNONYMS`
> maps both to `deprecated` for every kind (measured at this head —
> `read_caller_status('retracted', kind=':Subject')` returns `deprecated`). That row is owner-approved
> text inside the approved hunks, so it is not this edit's to rewrite; like the other two it is owed to the
> owner on #11824, under the same exact-text gate.
>
> **What did NOT change:** the §4 field tables other than those five rows; every `Impl` status; the
> valid-time rules (§4.7); the pack-declaration mechanics; and every stored value. Nothing is migrated
> here — the stored-rows rewrite is a separate, owner-authorised step tracked on #12855.
>
> **Why this is a model change and not a status report:** the four-word set and the `goalState` removal
> are *what we want*, stated as the specification. Whether the code already matches is a different
> question with a different home: the plan's slices
> (`docs/plans/2026-11-16-state-lifecycle-implementation.md`) and the issues that track them (#10371,
> #12855, #13034, #13035, #13100).
>
> **Changelog v3.35 (2026-11-13 — the temporal-immutability constraint states the model, not its enforcement):**
>
> **Owner approval of the exact changes:** 2026-11-13, given in-session. The approval's artifact is the
> text itself: what §5 carries below is what was approved.
>
> **What changed.** §5's Point-status vocabulary previously stated the temporal-immutability constraint as
> a report on which doors enforce it. It now states the constraint, and the report is gone from the file.
>
> **What the file now says** (the approved words, quoted in full):
>
> > **A terminal claim's temporal record is immutable.** Once a claim reaches a terminal status, its
> > valid-time window (`validFrom`, `validTo`, and their precision markers), its transaction-time expiry
> > (`expiredAt`), and its occurrence anchor (`when`) no longer change. Content and metadata stay
> > revisable: a revision is a newer assertion of the same identity, not a restatement of when the claim
> > held.
> >
> > **Consequence:** a stored inverted window (`validTo` before `validFrom`) on a terminal claim cannot
> > be corrected — it is reported, not repaired.
>
> **The history that was removed, recorded here.** The constraint was reached in stages: the lifecycle
> guard and its terminal predicate (#2498), its extension to `update_point` (#7819), the replay fold's
> tolerance of a later same-id revision (#3305), the closure of `update_entity`'s Point arm — the door
> that could resurrect a terminal claim or rewrite its window (#9649) — and the window damage the
> inverted-window audit still reports (#4021).
>
> **One residual from the removed paragraph, recorded here because it is not a fact about the model.**
> The draft→live promote arm on `update_point` does not read the legacy `outdated` flag, so a point that
> is flag-dead (`outdated=true`) with a NULL status can still be given `status='live'`, and the flag
> keeps it terminal for readers. Measured at this change: that call is still ACCEPTED and lands
> `['live', outdated=true]`, while `update_entity` refuses the same shape. §5's `outdated` row already
> states the rule (*"Terminal on every read surface and for every lifecycle transition"*), so this is a
> code lag against the model — a work item, not a property of it. The `_update_entity` note in
> `tortoise/sdk.py` points here for it.
>
> **The file header gains a rule against the recurrence:** *"No issue state, no change history."* New
> prose names no PR, issue or build status as history. The rule is scoped to new prose because the file
> retains references that record where a term or a decision lives; sweeping those is a separate change.
> The `Convention` line loses its `(v3.6, #909)` version-and-ticket tail for the same reason.
>
> **Changelog v3.34 (2026-11-12 — issue #11824 — the successor clause becomes a definition of the word):**
>
> **Owner approval of the exact changes** is on record on #11824 (comment `6815950417`, the decision relay:
> it quotes the owner's verbatim answers and states each one's provenance). This entry records the change;
> **v3.33 → v3.34** because one sentence cannot carry two meanings under one version, and a citation to
> `v3.33` must not be ambiguous between the sentence that landed on 2026-11-11 and this one. The build of
> the guard is still not part of this change — this is the model.
>
> **v3.34 lands this sentence, and this is the sentence the file carries:**
>
> > **Core Object types accept `draft`, `live`, `superseded`, `deprecated`, `archived`, `in_progress`,
> > `completed`; an Object created without a status stores none and reads as `live` (#9974 R1 — never a
> > fabricated `live` write). `superseded` means replaced: it names the successor; a retirement
> > with no successor is `archived`; `deprecated` is an independent terminal state and needs no successor.
> > A journal rebuild is unchanged and still restores a supersession recorded without a successor.
> > `outdated` and `retracted` are not Object lifecycle words (read-only, retained for legacy data).
> > Pack-declared kinds validate against their own declared words.**
>
> **What each scope fixes, and why the previous wording could not stand.** (1) **`draft` stays** — the
> owner's ruling is that an Object may be a draft; what changes is that the sentence no longer implies the
> write defaults to a stored `live`. The code stores nothing and an absent status READS as live, because
> `coalesce($st,'live')` was removed as a fabricated birth in #9974 R1. (2) *"a removal with no successor
> is `archived`"* redirected **every** `deprecated` write to `archived`, because a deprecated Object is
> terminal and by definition has no successor — erasing the difference between *something replaced this*
> and *this was wrong*. The clause is now stated through the replacement reading ("`superseded` means
> replaced: it names the successor"), and `deprecated` is stated as an independent terminal state. ⚠️ The
> landed wording still says *"a **retirement** with no successor is `archived`"*, and `deprecated` is a
> retirement — so the two clauses sit in tension even with the `deprecated` carve-out beside them. That is
> **owner-approved text**, so it is a follow-up on #11824, not a defect fixed here. (3) **The successor clause is stated as a DEFINITION OF THE WORD, not as a description of a door.** The
> previous wording — *"at the write door `superseded` requires the successor"* — was MEASURED FALSE of the
> generic doors (`create_object(..., status='superseded')` and `update_entity(<object>, status='superseded')`
> both store `status='superseded'` with `supersededBy` absent), so a guard builder reading it concluded the
> door was already covered or built a refusal `sdk.py` calls an **over-block**. The clause now says what the
> word MEANS — *`superseded` means replaced: it names the successor; a retirement with no
> successor is `archived`* — which is true of the vocabulary and enforceable by the unbuilt guard, because
> `archived` is a legal successorless route for a **retirement**. ⚠️ **That does NOT retire `sdk.py`'s
> over-block objection**, and an earlier draft of this entry wrongly said it did. The shape `sdk.py` protects
> is not a retirement: it is *no longer current, replacement not yet known* — the state the extractor's
> owner-ruled policy needs, and one `archived` cannot express (see THE GAP IS REAL, BELOW). So that objection **still
> stands for that shape**, and the guard must not refuse it on the strength of this clause alone. The **journal rebuild**
> carve-out is kept and must be: `_fold_object_superseded` folds `supersededBy` from
> `ev.get("supersedes_by") or ""`, and `sdk.py` records the id-only legacy `ObjectSuperseded` as a
> legitimate record row, so a refusal at the rebuild would break §11's reconstruction guarantee.
>
> ⚠️ **The SAME cell carries a sentence this entry does not fix, and it is the one read first.** The row opens with
> *"Write-through cache of lifecycle events (ObjectRegistered→live; …)"*, while the clause this entry lands says an Object created
> without a status stores none and reads as `live`. That opening is **pre-change build record and already recorded as WRONG about the
> code** — see the #9974 entry below, which parks the exact replacement wording on **#9974** because editing it needs the owner's
> approval of the exact text. It is called out here rather than left implicit because the two sentences now sit in one cell: read
> together, they invite a guard that stamps `status='live'` on a statusless record — the *fabricated birth* #9974 R1 removed. Until
> that parked wording lands, this entry's clause governs and the parenthetical describes the fold as it was.
>
> **Why the clause became a definition rather than a narrower door rule (research, 2026-11-12).** These systems agree on the point this
> clause is about, and do NOT agree on how history is kept — so only the narrow claim is made here. **None of them requires the CALLER
> to name a successor** to mark something no-longer-current: Graphiti/Zep sets an edge's `invalid_at` to the invalidating edge's
> `valid_at` and lets the SYSTEM link them; Cognee's conflict review labels a contradicted fact `superseded` and its counterpart
> `current` (`cognee/tasks/memify/review_conflicts/schema.py` — `ReviewedConflict.current` / `.superseded`), with no successor
> argument from the caller; mem0's
> **Supersede** action ("marks an older fact as outdated when a newer one contradicts it", always on, all plans) infers both the
> supersession and its replacement link in the background — `replaced_by`/`lifecycle_state` are written by the system, not
> passed by a caller. ⚠️ **Four corrections to an earlier version of this paragraph, each falsified by review.** (a) It said *"Every
> agent-memory system surveyed uses **soft revocation** rather than deletion"*; arXiv 2609.08258v1 (*"Revoked but Still
> Authoritative: An Empirical Study of Revocation Enforcement in Agent-Memory Systems"*) says **"Many** agent-memory systems
> preserve history through soft revocation", and its §4.1 names two of the five it measures (cognee, langmem) as deleting the superseded
> record outright under direct insertion — a universal claim is exactly wrong, and cognee is named above. The paper is
> **v1 of 2026-09-08** (its submission date — it states no measurement window and names no cognee version), which is BEFORE the
> 1.6.5 conflict review cited above, so it records cognee without a fact-level
> contradiction step while the same paragraph credits it with one — both are true of their own version (the review's is 1.6.5, released
> 2026-10-16), and the version is named
> here so the two do not read as a source refuting its own example. (b) It said
> *"mem0 and Letta have no successor concept"*, which is false of mem0 (its Supersede feature carries a system-inferred replacement
> pointer) and was never verified for Letta from a primary source. (c) It named Cognee's `close_node()`, which cognee removed in 1.6.5
> (2026-10-16) — an API that no longer exists. (d) It pointed two different citations at the wrong place: the sentence about cognee and
> langmem deleting the superseded record outright under **direct insertion** is **§4.1**'s (§3.3, *"Memory systems"*, records only
> that they *"retain nothing after an update"* — not scoped per insertion mode; its Table 3 mechanism cell,
> *"prune-and-reingest; no fact-level contradiction step"*, is what (a) relies on — while the direct-insertion form of that claim is
> §4.1's), and the `current`/`superseded` labelling above was cited from `cognee/modules/conflicts/methods.py`, which first exists
> in **1.6.6** (a dataset-authorized conflict API that *imports* `cognee/tasks/memify/review_conflicts/`, not a move of it), while
> the review it describes is **1.6.5** — there the labels are declared in `cognee/tasks/memify/review_conflicts/schema.py`
> (`ReviewedConflict.current` / `.superseded`), carried per fact as `AcceptedConflict.fact_statuses` (`models.py`), and applied via
> `STATUS_PRIORITY` (`write_conflicts.py`). Both verified 2026-11-12 against the paper's HTML build and cognee tags
> `v1.6.5` / `v1.6.6`. What survives all four is the narrower, load-bearing claim:
> **the successor pointer is system-inferred, so no caller is required to supply it.** The tension runs the other way too — and this
> next sentence is the entry's OWN REASONING, not a sourced finding: an earlier version put it in quotation marks with no
> attribution, and it appears in neither the cited study nor any comment on #11824, so it could not be checked from the artifact.
> Stated plainly: when the WORD means "replaced", the pointer is not optional, so a tombstone that says `superseded` without
> recording what superseded it records a timestamp and no replacement. Both hold at once only if the word carries the
> pointer and the successorless case is a different word — which is what this sentence now says. The same survey's measured
> failure mode is the one already tracked here: that study of five stores found *"no system enforces revocation by
> default"* — the mark exists and retrieval ignores it, our #11825/#11826 exactly.
>
> ⚠️ **THE GAP IS REAL AND NO WORD IS WARRANTED YET — `stale` was considered and WITHDRAWN.** The vocabulary has no word for
> *no longer current, replacement not yet known*, the state the extractor's owner-ruled policy needs (*"mark stale now, supersede on
> re-inference"*, `stale ≠ wrong`). That gap is why the `status='superseded'`-without-carrier shape came into use, and why refusing
> it read as an over-block. What was measured about the writer is narrower than "nothing can produce it": `invalidate_point(id,
> corrected_by_id)` requires the corrector, so **the invalidation path** cannot mark something no-longer-current without naming a
> successor — but the shape IS reachable and already in use through `update_entity(<Subject>, status='superseded')` and
> `create_object(name, status='superseded')`, which store it with `supersededBy` absent (`sdk.py:5267-5273` says of the mirror
> shape "*it is a shape in use*"; the measurement recorded under (3) above). What withdraws `stale` is not that the state is
> unreachable: it is that `archived` does not cover it either (the paragraph above on `archived` as a successorless route), the vocabulary's own `outdated` flag does not carry the
> distinction (§4.1: the flag and the `CORRECTS` edge *"do not distinguish the two"*), so a word would also need a consumer, and
> there is none —
> `archived` **and** `superseded` both leave retrieval and belief (`TERMINAL_STATUS_VALUES` → `TERMINAL_EXCLUDED_STATUSES`), so a
> third terminal word changes nothing a reader or a retriever would act on. ⚠️ That argument does not rest on terminal being
> frozen: it is not — `update_entity`'s Point arms carry no lifecycle guard, so a `retracted` Point can be flipped to `live`
> (the §5 paragraph as it then stood, tracked as #9649; it was **OPEN**, `state_reason: reopened`, on 2026-11-12 after this
> very entry's merge text closed it by keyword accident — the correction block below records the fix), and the `:Object`
> write path carries no status vocabulary guard at all, so an
> `archived` Object can be given `status='live'` (`docs/architecture/EXTRACTOR-V4-ARCHITECTURE.md:1076`, tracked as #10371 — a
> Point-arm fix cannot close it). Policy B therefore stays
> **unimplemented**, and when it is built it needs a word *then*, with a producer and a revival path that respects both — its own
> change, not this one. **`archived` does not close policy B**: it is the retirement route, not the replacement-not-yet-known one,
> which is why the clause above is buildable without an expansion **and** why `sdk.py`'s over-block note still stands for that
> shape (the same paragraph above on `archived`, and the owner's relay, `#11824` comment `6815950417`: *"`archived` does not close policy B"*).
>
> **⚠️ CORRECTION APPENDED 2026-11-13 — the Point half of the paragraph above is no longer true.** `#9649` was
> fixed (PR #12325): `update_entity`'s Point arm now applies the lifecycle guard and refuses a lifecycle write
> on a terminal Point — measured: `update_entity(<superseded>, status='live')` and
> `update_entity(<terminal>, validTo=…)` are both REFUSED, with content/metadata revisions still accepted
> (the #3305 carve-out). So *"a `retracted` Point can be flipped to `live`"* is history, not current state,
> and the v3.34 argument must not be read as resting on it any more. **What survives, and is the load-bearing
> half:** the `:Object` write path still carries no status-vocabulary guard at all (**#10371**, open), and
> policy B still needs a word *then*, with a producer and a revival path. `archived` still does not close
> policy B.
>
> **⚠️ CORRECTION APPENDED 2026-11-15 — the `:Object` EXAMPLE in the paragraph above is also history.** The
> write-path half of `#10371` was built by #12745 (`52c8b8f413`): the `:Object` and `:Subject` arms now refuse a
> dead row's `status` transition to a NON-dead word. So *"an `archived` Object can be given `status='live'`"* is
> no longer true — measured embedded at `main` @ `9e934efad5` + the #12790 slice:
> `update_entity(<archived Object>, status='live')` -> `ValueError: update_entity refused the status transition
> 'archived' -> 'live' on Object '…': 'archived' is TERMINAL for a :Object (ONTOLOGY §4.3)`, and likewise for
> `status='dead'`.
>
> ⛔ **The refusal is NARROWER than "a lifecycle write on a terminal Point"** — the phrase the Point correction
> above uses, where it also covers the validity window. The `:Object`/`:Subject` guard keys on the status
> word ALONE, so measured at the same head on an `archived` Object, `validTo='2026-02-02'` -> ACCEPTED,
> `status='archived'` beside a `title` edit -> ACCEPTED (an entailed status is not a transition; the guard's own
> `#9649` F4-2 note says so, because a generic tenant PUT is a read-modify-write), and `status='superseded'`
> (dead to another dead word) -> ACCEPTED. Read it as *"a terminal row cannot leave its dead set by a status
> word"*, not as *"a terminal row is immutable"*.
>
> **What survives, and is still `#10371`:** the status-*VOCABULARY* guard (the "Still unbuilt, deliberately"
> block below) — measured at the same head, `update_entity(<live Object>, status='dead')` and
> `status='nonsense-word'` are both ACCEPTED, because the guard asks only whether the row is DEAD, never whether
> the word is declared. The guard's message cites "ONTOLOGY §4.3" for that rule, but §4.3 states the Object
> status vocabulary, calls `deprecated` "an independent terminal state" and describes `superseded` as "means
> replaced" — it does not say a terminal Object cannot return, so the CODE is the authority for this refusal
> until §4.3 carries the sentence.
>
> **Still unbuilt, deliberately:** the guard that enforces this vocabulary, including the AX three-part
> refusals (`status='outdated'` naming both `archived` and `superseded`; one refusal shape across
> Point/Subject/Object — measured: `:Subject` **already** raises the correct shape,
> `ValueError: Invalid status 'outdated' for a :Subject. Must be one of: archived, deprecated, draft, live,
> superseded`, for `None` and every undeclared word alike, so the Object arm should match it rather than
> invent one). Tracked on **#8166** (same root as **#10371**), where the buildable contract is recorded.

---

> **Changelog v3.33 (2026-11-11 — issue #11824 — a core Object kind gets a declared lifecycle vocabulary, and one stale tracker flag is recorded):**
>
> **Approval** is the owner's decision `D2 — A` on #11824 (2026-11-11): core Object types get their own
> lifecycle vocabulary, validated per kind. This entry lands that decision comment's **proposed §4.3
> sentence verbatim** — it is that comment's own text, not a re-draft of it. This entry records the
> change; **v3.32 → v3.33** because a model statement moves. The **build** of the vocabulary guard is not
> part of this change — this is the model.
>
> **§4.3 gains a declared write vocabulary for CORE object kinds** — `draft` / `live` / `superseded` /
> `deprecated` / `archived` / `in_progress` / `completed`. The load-bearing parts are: `superseded`
> requires the successor in the same write (a removal with no successor is `archived` — the D7 two-arm
> rule the extractor architecture already states), and `outdated` / `retracted` are **not** Object
> lifecycle words. The reason `outdated` must be refused rather than tolerated is measured: it is
> terminal to belief propagation (`ep.py`, via `TERMINAL_EXCLUDED_STATUSES`) while being **current** to
> all four Object retrieval legs (`search_engine._STATUS_FILTERED_LABELS` / `OBJECT_TERMINAL_STATUSES`),
> so the same word means two opposite things (#11826). Validation stays **per kind**: a pack-declared
> kind keeps validating against its own `statuses` (declared per kind in the pack manifest, `kindDefs[].statuses`, and
> enforced by `status_folds.py`), which is why this is a core-kind default and
> not the shared closed set `EXTRACTOR-V4-ARCHITECTURE.md:1076`/`:1084` forecloses.
>
> **A consequence worth stating here rather than leaving to be rediscovered:** §4.3's own `status` row
> calls the property a *performance cache of lifecycle events*, so the write this vocabulary guards is a
> cache write. Under `docs/ax/ax-principles.md` (#10183) every refusal it produces must carry **three
> parts** — that it refused, exactly what failed, and exactly what to do — and where the caller's meaning
> is ambiguous the refusal must **name the choice** rather than pick one (`status='outdated'` therefore
> refuses pointing at both `archived` and `superseded`). The refusal wording itself is AX behaviour and
> lives at the decision site, not in this file (§4's placement rules).
>
> **One stale tracker flag is recorded here, and one proposed "correction" is withdrawn — neither is a
> model change.** (1) §4.7 named **#7818** as the tracker of the closed-vs-half-open boundary decision;
> #7818 is CLOSED (`COMPLETED` 2026-10-18, as "already delivered" by PR #8956) while `_covers` is still
> closed-interval, so that open decision has **no** live tracker. The flag is recorded **here** and not in
> `ONTOLOGY.md`, because an issue's open/closed state and the narrative of what changed are the build
> record, not the model (§4's placement rules — the rule `tests/test_extractor_v4_citation_rot.py`
> enforces); the ontology keeps the `tracked at **#7818**` anchor its pin requires and states nothing
> about its state. (2) An earlier draft of this entry also recorded §4.5's *"answered no in #2725"*
> attribution as measured FALSE, resting on #11825's finding that #2725 "contains **no reference to
> Events**". **That finding is wrong, so the correction is withdrawn before landing:** #2725 carries a
> comment (`#issuecomment-5619843002`) whose `### A.2 KEY QUESTION — can an Event carry current state, or
> only a dated fact?` is answered *"Only a dated fact. Unambiguously, and this is enforced at three
> independent layers"* — the ruling's own home, and exactly what §4.5 attributes to it. The absence was
> measured against the issue **body**, which holds no occurrence of "Event", while the issue's comments
> hold 35. §4.5 therefore keeps its attribution — it was never stale. What *is* stale is the state the
> ruling leaves behind (write accepted, belief honours it, every retrieval leg ignores it), which is
> tracked at **#11825**.

---

> **Changelog v3.33 (2026-11-11 — issue #11827, landing #11915 with it — a value carries no temporal slot of its own; `asOf` retired):**
>
> **Owner approval of the exact changes** is on record on #11827 (comment 6805834755, 2026-11-11, *"text approved"*): two appended blocks, §4.7's clause and §4.1's **Values** paragraph. Both are applied **verbatim**. This entry records the change and bumps **v3.32 → v3.33**, because a model statement moved.
>
> **What the model now says.** §4.7 gains one clause — *a value carries no temporal slot of its own*: a stored number's instant is the CARRIER's valid-time start (`when`/`validFrom` on a `Point`, `startedAt` on an `Event`), never a field of the value, and where a value names no instant the carrier's absent-start rule applies and the write path **reports** it rather than inventing one. §4.1 gains the **Values** paragraph: a value is a number plus a reference, kept as flat sibling properties on its carrier, with the reference's standard deciding the fields (money = ISO 4217's `amountMinor`/`currency`/`minorUnitExponent` plus `verbatim`), and **a date is not a value shape**.
>
> **What was retired, and why it was a second name.** `asOf` (added by WS-C OD3 as an "assertion date ≠ occurrence time" axis) was **written and read by nothing**: no production reader in `read_money_value`/`total_minor`/`ratio_bp`, no in-tree reader of the record column. Measured on an embedded graph, one sentence carried the same instant three times — `[when, validFrom, asOf] = ['2026-03-31','2026-03-31','2026-03-31']` — and in the damaging direction (`when=None`, `asOf='2026-03-31'`) the node's only date was invisible to `get_historical_knowledge`, so a value asserted on 2026-03-31 read as **true at 2020-01-01**. OD3's rationale rests on a reading of `when` that §4.7 overrides, so this is a workaround for a disagreement inside our own ontology, not an axis. The owner's ontology-hygiene ruling of 2026-11-11 (prefer the approved slots; expand nothing) is the decision.
>
> **Build record (this is what the change did to the code, not to the model).** `tortoise/money.py`'s shape drops to four fields; the asserted-date derivation is lifted out of the money path into `value_normalizer.asserted_date` and feeds `validFrom` **only when the model returned no `when`**; `public.point.as_of` is dropped by a forward, append-only migration (`20261110000001_record_point_retire_as_of_11827.sql`) — the value is recoverable from the journal (`PointAdded.point.asOf`), and a legacy node keeps the graph property, inert and unread, still declared so replay does not warn. **Percent** gets its storing shape in the same change (`tortoise/percent.py`, #11915 — owner D6a: one change, not two), which is why §4.1's approved clause now names ratio/duration/quantity as the shapes still without one (see the status note at the clause).
>
> **OVERRIDES:** WS-C design §3/OD3 (*"`asOf` … leave it absent when the text states no date"*, i.e. the value owning an assertion date) — the value owns no temporal slot; the carrier's valid-time start is the one slot, per the owner's ontology-hygiene ruling of 2026-11-11. The marker is recorded here **and on the issue**, never inside `ONTOLOGY.md` (a build record belongs in this changelog — `docs/ax/ax-principles.md` §4, from #9202's placement rules).

---

> **Changelog v3.32 (2026-11-08 — issue #11083 — `ownedBy`'s range opens, and `produces` becomes a Layer-2 meaning):**
>
> **Owner approval of the exact changes** is on record on #11083 (comment 6667121779, 2026-11-05, "Approval
> record for the ontology edits"), with the provenance corrections relayed in comments 6714848519 and
> 6715090436 (2026-11-08). The change was landed by PR #11543; this entry records it, and bumps
> **v3.31 → v3.32** because a model change moves the version.
>
> **Two model statements move.** (1) §3.6's `ownedBy` range widens from `Entity → Subject` to
> `Entity → (Subject | Object)`. Ruling (c) makes the target deliberately open so one predicate covers both
> *the fund owns the investment* and *the investment is a stake in the fund*; the sense is then carried
> per row by a `direction` on the declared relation, never inferred from the endpoints. (2) §8 gains
> **`produces` as a Layer-2 meaning** with mechanism `IMPL` and direction `<-` (target → source):
> production is not causation, and the pre-existing mapping of `produces` onto `causes` both changed the
> meaning and inverted the direction (the shipped declaration is `asset → program`, i.e. product →
> producer). `produces` therefore **leaves** `SEMANTICS_TRANSITION` and stops being a "retired spelling" —
> §3.9's declaredness paragraph is corrected accordingly, because it still listed `produces` as retired and
> would have told the next reader that `semantics="produces"` must warn. It does not.
>
> **`funds` is NOT part of this change.** The 2026-11-05 note promoted both `funds` and `produces`; #7848's
> correction of 2026-11-08 **withdrew `funds`** on #2766's *"does the machine have to ACT on it?"* test —
> `funds` is a Layer-3 label, it stays a key of `SEMANTICS_TRANSITION`, and the durable `funds` relation
> rides an existing meaning with `funds` as its predicate. Do not promote it on the strength of this entry.

---

> **Build record for v3.31 (2026-11-02 — #9974 R1 / PR #10524 — `ONTOLOGY.md` is NOT modified; two texts are PARKED awaiting the owner's approval):**
>
> **What the code now does (build record, no model change).** #9974 R1 (PR #10524) moved the status fold so a
> birth status is **DERIVED-OR-ABSENT**: `projection/entities.py` `_upsert_subject` writes `s.status=$st` and
> `_upsert_object` writes `o.status=$st` (was `status=coalesce($st,'live')` in both), and
> `sdk.py::_entity_door_props` no longer fabricates `out["status"] = "live"` on the create door. So a birth
> writes the record's OWN value where the record states one, and writes nothing where it does not
> (`SET x = NULL` REMOVES a property — the #7936 rule the same `ON MATCH` arm already carries). An absent
> status still READS live, which is existing doctrine and unchanged: `live._terminal_excluded`'s NULL arm,
> §11's cache rule, and the decision at
> `docs/epics/2026-10-10-7879-postgres-record/02-identity-and-placement.md` §2.6 (*"`status` — DERIVED (a
> cache) … projection-owned CACHE"*). **The model statement is untouched**: `status` was already ruled a
> DERIVED cache. No version bump and no `updated:` change — no model statement moved, and (see below)
> `ONTOLOGY.md` itself is byte-identical to `origin/main` in this PR.
>
> **⚠️ Deliberate consequence, stated: the projection-baseline FORMAT moves 4 → 5.**
> `consistency.py::_PROJECTION_STATE_FORMAT_HISTORY` is now `(1, 2, 3, 4, 5)`, so `_PROJECTION_STATE_FORMAT`
> is 5. `_entity_node_view` folds `status` into the baseline digest and the released fold seeded
> `coalesce($st,'live')`, so every entity registered by a producer that never stated a status loses the
> property on the first post-upgrade replay — `db_hash` moves while the journal does not. Without the bump
> that is a sticky `unrecorded-mutation` on a healthy graph (`record_projection_state` is gated on `ok`);
> with it, every existing `<journal>.projection-state.json` is a KNOWN predecessor that **re-baselines on the
> next recording run**, and the operator is told so: `projection baseline MIGRATED (format 4 -> 5)`. ⛔ **The
> cost, stated so it is not read as a free pass: `unrecorded-mutation` detection is BLIND for that one run**,
> and a graph write that bypassed the journal before this run cannot be seen by the new baseline — so an
> operator who suspects an out-of-band mutation must establish it by other means rather than by comparing
> across this run. Same consequence and same remedy as v1 → v2 (`tags`), v2 → v3 (the `(label, id)` re-key)
> and v3 → v4 (identifier aliases), all argued at `consistency.py:1142-1205`.
>
> **⛔ `ONTOLOGY.md` is deliberately UNMODIFIED, and this is the second ruling on the question.** Two later
> reviewers disagreed about this file, so both judgments are recorded here rather than left for the next lane
> to re-derive:
>
> 1. Review round 2 (P2) asked for `ONTOLOGY.md` to move with the change, because §2's `Procedural` row and
>    §4.3's `Object.status` row still print `ObjectRegistered→live`, and §4.2's `Subject.status` row still
>    prints *"SEEDS it ON CREATE (`status=coalesce($st,'live')`)"*. Those three sentences are now STALE build
>    record — they describe the fold as it was.
> 2. The head-`45d004b9b` review (ISSUE 1, blocking) established that **correcting them in place is not a
>    citation fix**. Two of the three replacement clauses asserted a *semantic* proposition — *"ABSENT when the
>    record states none and ABSENT reads LIVE"* — that appears nowhere in `ONTOLOGY.md` on `main`, i.e. new
>    normative text, not a restatement of a stale cite. That needs the owner's explicit approval of the exact
>    text, and no such approval is recorded anywhere reachable.
>
> **The second ruling governs**, so the three cells were reverted to their `origin/main` text and this entry
> carries the build record instead of the model file. ⛔ **The consequence is stated, not hidden: those three
> sentences in `ONTOLOGY.md` are now WRONG about the code** and stay wrong until the owner approves a
> replacement. Per this file's routing rule the *build* record belongs here, not in the model; per
> `ONTOLOGY.md`'s own rule the *model* text cannot be edited without that approval. Both parked texts — the
> three cell replacements and the 37-line §4.3 consumer note (*"Querying liveness — do NOT filter the literal
> `status:'live'`"*, withdrawn for the same reason by the previous head) — carry their exact proposed wording
> on **#9974** (comment, 2026-11-02), so the approval question arrives with the text in hand rather than being
> re-derived.
>
> ⛔ **Corrected after the 2026-11-02 delta review: an earlier version of this entry claimed "what a consumer
> needs is already stated by the unmodified cells". That was WRONG, and it is the one part of this record a
> reviewer had to falsify.** Those cells describe the **pre-change** fold (`ObjectRegistered→live`,
> `status=coalesce($st,'live')`), so they are exactly where a consumer learns the OLD behaviour. The rule
> itself is unchanged (`status` is a cache of the event stream — §2's Procedural row, the §4.2/§4.3 `status`
> cells, §11's derived-cache rule — and an absent status READS live); what was missing is that the cells no
> longer tell anyone **how to query it**. Publishing the trap here, because no model document can carry it
> until the owner approves one (above), and a lane that reads only the cells will get it wrong:
>
> **⚠️ The consumer trap: a literal `status:'live'` filter now matches ZERO rows for a status-less birth.**
> Cypher answers a missing property with `null`, and *"testing any value against null, either with the `=`
> operator or with the `<>` operator, always evaluates to null … In the case of a predicate used in a `WHERE`
> clause, anything that is not true is interpreted as being false"* (Cypher manual, *Working with null*). So
> `MATCH (o:Object) WHERE o.status = 'live'` **silently drops the very Objects that are live** — the sharpest
> form of the regression this change could have created, and it is why every in-repo read surface was swept
> before this landed: the Object legs go through the NULL-tolerant predicate (`TortoiseSDK._belief_timeline`'s
> `_terminal_excluded('o.status')` arm; `projection/entities.py`'s `_fold_object_superseded`
> computes `WITH o, (o.status IS NULL OR NOT (o.status IN $excluded)) AS live`), `audit.py:634,645` spells the arm out (`active.status IS NULL OR active.status = 'live'`), and the
> retrieval legs take their family vocabulary from `search_engine._status_vocab_for(label)`. None of them
> relies on the literal. **Filter on the
> predicate, never on the literal:** `live._terminal_excluded` (whose composition is
> `(clause IS NULL OR clause <> '<every excluded status>')`) via `search_engine._exclude_status_clause` +
> `search_engine._status_vocab_for(label)` (the ONE place the family → vocabulary/flag decision lives), or —
> on a value already read out — `live.status_as_reported`, the ONE declaration for what an ABSENT status
> reports (`'live'` for a status-carrying label, `''` for an `:Event`). **Scope of the trap:** `:Object` and
> `:Subject` only. `Point` births keep the `#7856` born-live contract and still STORE `status='live'`, so the
> `MATCH (p:Point {status:'live'})` idiom printed in **§5's Point Status Vocabulary**
> remains correct as written — cited by SECTION on purpose: a line number is what
> `#15179`'s edit to `ONTOLOGY.md` broke, and a section pointer survives the next insertion.

---

> **Changelog v3.31 (2026-10-26 — issue #9202 — the END's state is SETTLED, and the write door SHAPES or REFUSES):**
>
> **Owner rulings, 2026-10-26 (Daniel Ospina): the spec text approved verbatim, then the STRUCTURE of where it
> lives ruled on.** This entry records the model statement that replaces the sentence *"Whether that state
> should instead read `unknown` / `open` is **#9202's owner decision** and is NOT settled by the gate"* —
> the gate question that had been open since the 2026-10-20 coverage entry and the 2026-10-24 write-door
> entry below — and records the second ruling that split ONE approved package into its three homes.
> **`ONTOLOGY.md` is bumped v3.30 → v3.31** (a model change moves the version), the bump approved as its
> own item because that document's CRITICAL RULE gates its own version/`updated:` lines. **This file carries
> its own *"no modification without approval"* line; the 2026-10-26 ruling REQUIRES this entry and records
> that this file is not gated** — stated here so the conflict is visible rather than assumed away.
>
> **Where this lives (the 2026-10-26 structure ruling — this is a MOVED change, not a re-decided one).**
> `ONTOLOGY.md` is canonical and states the **model only**: the in-line §4.7 edit states that an end which is
> stored but names no instant is an un-datable END reading `end_state: "unknown"`, that `END_KNOWN` means
> **dated** not **present**, and that `END_OPEN` stays reserved for an ABSENT end. Everything that is
> **agent-UX behaviour** — the marker vocabulary, the shape rule, the receipt, the refusal wording, and the
> logging/counting — is annotated at the **decision site** (`validity.read_caller_end`,
> `validity.END_UNKNOWN_MARKERS`, `validity.END_WRITE_OUTCOMES`, `sdk._shape_or_refuse_caller_end`,
> `sdk._with_end_receipt`) and documented on the **tool surface** (`config/surface-manifest.yml`'s
> `tortoise_create_point` / `tortoise_update_point` `job` cells, and the `valid_to_shaped` rows in
> `docs/product/mcp-sdk-surface.md`). None of that text is new: it was already written at those homes, and
> the ontology's copy of it is withdrawn rather than re-homed. The `agent-UX` paragraph that stood in §4.7
> for one commit was 45 added lines (a marker catalogue, the receipt, the refusal narrative, the
> logging sentence and a test-name catalogue); the in-line replacement is 20 lines, and every sentence withdrawn
> from it is accounted for in the PR's triage table.
>
> **The model statement.** `END_KNOWN` now means **dated**, not **present**. `validity.end_state` gates
> it on the bound's own orderability (`_names_an_instant`, the `_created_sort_key` measure
> `effective_precision` and `_covers` already order with), so a stored end that names no instant reads
> **`end_state: "unknown"`** — an **un-datable END**: the fact ended, at a time we cannot pin. It is the
> same state the DECLARED marker (`validToPrecision = "unknown"`, no `validTo`) produces, and it fires
> the same reply-level `end_state_unknown` / `indeterminate_end_ids` flags. `END_OPEN` stays reserved
> for an **ABSENT** end: a column carrying a value is an ASSERTED end, so "no end was recorded" is a
> claim the record contradicts, and reading a present-but-un-datable end as still-true is the
> fabricated-coverage hazard the vocabulary exists to prevent (#2349/#2350). This also closes the
> contradiction where the same read block reported `valid_to_precision: null` beside `end_state:
> "known"`.
>
> **What ELSE changed — the write door, on the existing caller-bound gate.** `create_point` and
> `update_point` now read a caller's `validTo` for INTENT on the way in, on that same orderability
> measure, and tell three kinds of input apart. **A recognisable instant is accepted**, and
> representational variance is **normalised silently** (`2024-3-1`, `2024/03/01` → `2024-03-01`): the
> caller finished their sentence, so there is nothing to report. **A value that declares no date**
> — blank, or a human uncertainty marker (`TBD`, `TBA`, `TBC`, `unknown`, `N/A`, `NA`, `-`, `--`, `—`,
> `?`; case- and whitespace-insensitive) — is **SHAPED** into the canonical un-datable form: no end
> value plus `validToPrecision = "unknown"`, with **the caller's token echoed in the write reply** as
> `valid_to_shaped`. **A value that attempts an instant and fails, or carries no recoverable intent** —
> an impossible calendar day (`2026-02-30`), a month 13, an epoch supplied as a **string**,
> `"not-a-date"` — is **REFUSED**, naming the fault, the repair, and the forms the field accepts. Shape
> and refuse are both logged and **counted** (`validity.END_WRITE_OUTCOMES`): the ruling's own test for
> a vocabulary that is still too narrow is "the same refusal recurring for the same caller shape", and
> only a count can show that.
>
> **The receipt is what makes shaping defensible.** Shaping without an echo would merge a real typo
> (a `-` typed where a dash between two dates was meant) into "the author did not know", leaving no
> trace. The receipt is that trace, and it is why the *stored* form may be filled in at all: "ended, and
> I cannot say when" is exactly what the caller said, so the filled-in meaning and the caller's meaning
> are the same claim. That is the only place filling in is legitimate.
>
> **⛔ Two invariants that are not negotiable.** (1) **Every shaped token reads `unknown`, never
> `open`.** Mapping any token to `open` would alter a reading the 2026-10-25 ruling pinned — a second
> decision smuggled in as a side effect. (2) **Pre-existing rows are never re-validated and never
> migrated.** A row written before this change keeps its literal end and keeps reading
> `end_state: "unknown"`; the read path does not care which form a row carries, which is what keeps the
> two dialects byte-identical. A backfill would be a **new** decision, not a tidy-up.
>
> **OVERRIDES:** the repo's *"accept the caller's bound verbatim and only warn — never refuse"* (#6140,
> both ends) — a recognised uncertainty marker is shaped to the canonical un-datable form and an
> illegible attempted instant is refused, because a stored end is an **authored belief about when a fact
> stopped being true**, so finishing a caller's sentence for them can record a claim they never made.
> The protection that ruling existed for is untouched: it was there so a legacy record carrying junk
> would stay **supersedable**, and refusing here only ever blocks a value a caller supplies **now** —
> existing rows are never re-validated, and `supersede_point` resolves the predecessor's end from its own
> chain, not from a caller's `validTo`. **The constraint that produced the old rule is absent at this
> door**; that, not a change of mind, is why the reversal is safe.
>
> **Two reversals, recorded rather than quietly edited.** (1) *"stored verbatim"* (the write-door ruling
> of 2026-10-24, the entry below) — superseded by shaping. (2) *"a warning, never a refusal"* (#6140) —
> superseded **for this class only**, by the two refuse paths.
>
> **What did NOT change.** The `validFrom` (START) ruling: it keeps its #6140 **warning**, because that
> ruling named the start and nothing has reversed that half — shaping the start would re-open a reading
> it deliberately pinned. Coverage is unchanged (`_covers` skipped an unorderable end before and skips an
> absent one now — #9408). Every read surface is unchanged. `supersede_point`'s window resolution is
> unchanged: a predecessor whose end is canonically un-datable is dated by the successor's resolved
> start, and its `validToPrecision` marker is **cleared** rather than left beside the new date (measured;
> `supersede_point(..., valid_to_precision="unknown")` keeps it un-datable instead) — no inconsistent
> triple, and no caller `validTo` is consulted on that path.
>
> **Residuals, stated not fixed.** The unguarded `update_entity` Point arms remain a live route to a junk
> end (#9649), and `supersede_point`'s numeric-`valid_from` kwarg exemption is not a caller `validTo`
> write — so **the refusal is not airtight**. That caution is stated at the decision site (the
> `sdk._shape_or_refuse_caller_end` docstring) and here, not in §4.7: a residual is build state, and the
> canonical model document does not carry scope caveats about its own tool surface. The new reply field is
> a field on the two existing write doors, not a new tool or public SDK method; `tools/surface_manifest.py
> check` and `tools/surface-guard.py` both stay green, with the field recorded in the manifest's
> `response_fields` block.
>
> **Surface.** No tool or public method added, removed, or renamed. Two tool DESCRIPTIONS gained the
> accepted-`validTo` documentation §2 requires, which moves their derived `job` cells in
> `config/surface-manifest.yml` and their rendered rows in `docs/product/mcp-sdk-surface.md` — no
> re-cut, no counting change (81 tools / 147 public SDK methods unchanged).
>
> Pinned by `tests/test_validity_windows.py`: the **shaping matrix** over the marker vocabulary (canonical
> form + receipt), the **refusal matrix** (one row per named fault), a **control** that a real date and a
> readable format variant stay untouched and silent, and the reading pins left **green and unmoved** —
> plus `test_an_end_naming_no_instant_bounds_no_instant_even_for_an_unparseable_probe`,
> `test_an_un_datable_end_reads_unknown_and_fires_the_flags`,
> `test_the_two_un_datable_spellings_stay_distinguishable` and
> `test_the_un_datability_gate_does_not_widen_end_state`. §4.7 cites ONE of the four —
> `test_an_end_naming_no_instant_bounds_no_instant_even_for_an_unparseable_probe`, the coverage pin, in the
> same single-pointer style as the START paragraph above it — because a catalogue of test names is a build
> record, not the model. The write-door pin was **re-stated, never deleted**: under this ruling some of its
> rows are refused rather than stored, and a "simplification" that drops the matrix drops the only thing that
> would catch a silent reversion to verbatim storage.
>
> ⚠️ **Supersedes, in time order,** `## §4.7 — the write door says what an un-datable END means (#9202,
> write-door half, 2026-10-24)` near the end of this file, which still reads *"the END's reported state is
> still the owner's call"* and lists `end_state` under "What did NOT change". That entry was accurate on
> 2026-10-24 and is not rewritten; **its `end_state` claim and its "stored verbatim" shape are the two
> things this ruling reversed.**
>
> **Changelog v3.30 (2026-10-21 — issue #8745 — §4.6's `rawState` row states the model, not the build):**
>
> **The row no longer carries build status or tracker references.** Removed from it: *"no reader supplies an
> observation today (`#8740`, the tracked follow-up)"*; the `resolve_raw_availability(props, observed=…)` call
> signature; the `:Source`-property read-bag sentence that named the residual `#8739` and a source file path; the
> internal coverage list (`create_source`/`_upsert_source`, `_fold_source_versioned` → `_upsert_source`, the
> `SourceCreated` replay); and the module constant `raw_state.RAW_DELETION_MARKER_TTL` (now "the deletion-marker
> TTL", with the value and its rationale kept).
>
> **The row's retention authority is NAMED, not assumed.** Dropping the constant name removed the only thing on the
> line that tied its 10-day bound to an authority, so the row now cites **R1** *with the document that defines it* —
> `docs/retention-and-deletion.md`, whose `RAW_DELETION_MARKER_TTL` row is the **sole authority** for that guarantee
> window — beside §4.6's existing `(R2)` citation of `docs/durability-posture.md`, which lives in the version-record
> note below the table, not in the row. `R1` is the owner ruling *restore
> window ≠ retention window; no retention window on user **content***, stated in code at `tortoise/raw_state.py`, in
> `docs/retention-and-deletion.md`, and in `docs/plans/2026-09-18-4179-retention-deletion.md`; it is a resolvable
> citation, so it is **kept** — and it now resolves on sight instead of by lookup. (The constant NAME is build
> detail and belongs here; the ruling it implements is model, and the companion doc cites `R1` for this very row —
> a row that dropped it would leave that clause with no traceable basis.)
>
> **Two things KEPT because they are model authority, not issue state.** (1) The decision citation on the
> conditions clause, `(#3998 owner ruling, Option A, 2026-10-14)` — it records *why* the two-value vocabulary
> exists, and §4.6 cites decisions the same way elsewhere (`#3644`, `#5024`, `#3590`). The class the owner's ruling
> names is an issue cited as **build status** (*"no reader supplies one today (#8740)"*), not an issue cited as the
> **authority for a rule**. (2) The fail-closed sentence stays **scoped** — *"the availability resolution reads it
> fail-closed as `unrecognised`"*. An unqualified form would describe a write-off of a shipped read surface: the
> `:Source`-property read bag still serves a stored condition verbatim, which is the open gap at **#8739** — that
> fact is build state and lives here, not in the model.
>
> **Why.** `ONTOLOGY.md` states the model we want; *whether something is built* is this file's job, and its own
> header says so. The row had drifted into a status report — and a lane reading it as specification would take
> "no reader supplies one today" for a rule. Owner ruling, 2026-10-21.
>
> ⚠️ **Scoped to this row.** The ruling has NOT been applied section-wide: three other §4.6 rows still carry build
> status (`validFrom`'s "tracked on #3644 … no such path exists yet (#3590 S2)" and two version-record notes, "no
> `:Source` reader exists yet" / "**What remains open**"). Widening the approved span was not this change's to make
> — `ONTOLOGY.md` line 39 requires the owner's approval of the *exact* changes — so they are tracked at **#9497**,
> with the guard question (a section-wide negative arm needs an allow-list for authority citations) recorded there.
>
> **Nothing is lost.** The two open gaps the removed text described remain tracked at **#8740** (no reader
> supplies an observation yet) and **#8739** (the `:Source` read bag still serves a stored condition verbatim).
> Every *rule* in the row is unchanged: `rawState` recordable as `present`/`deleted`, **a deletion is an ACT**,
> the 10-day bound, `rawStateAt` minted on every state-carrying write, conditions never stored, the observation
> caller-supplied and never persisted, a recorded act winning over any observation, a stored condition read
> fail-closed as `unrecognised`, expiry authorising a journalled drop, and the property refused on the generic
> entity surface.
>
> **Changelog v3.29 (2026-10-17 — issue #3554 — the canonical `:Session` capture-container is declared, and §4.1's `speaker` row is corrected):**
>
> **A new model section (§4.8), recorded in its OWN release.** The `:Session` capture container
> had no canonical declaration: what a session node carries, which writer owns each property, and
> which writers can create one at all were re-derived per lane and answered differently. §4.8 now
> states the property set with its owning writer per property (mirroring the machine declaration
> `tortoise/session_schema.py`, whose writer/client inventories and scan predicate are re-runnable
> through `tools/session_retrofit_audit.py`), the convention the `id` row uses (an owner is a
> `SET <alias>.<prop>` writer; a `MERGE` key is **not** attributed), and the three D9
> **recorded-honest-gap** decisions #3554 owns: the turn-count shortfall that can hide under
> `capture_ok = true`, the capture_ok ordering against the post-verification read, and the
> non-monotone `entity_links_created` counter.
>
> - §4.8 (added by #3554, 2026-10-17): the canonical `:Session` capture-container schema and
>   its owning writers — the doc half of the machine declaration
>   `tortoise/session_schema.py`, plus the three D9 *recorded honest gap* decisions (the
>   turn-count shortfall under `capture_ok = true`, the pre/post-verification-read
>   `capture_ok` ordering, and the non-monotone `entity_links_created` counter). §4.1's
>   `speaker` row is corrected in the same change: BOTH hosted capture and the SDK write
>   it, via the one shared turn store (#3551/#3086), not the SDK alone.
>
> **Why this block exists as its own version.** The section was first recorded inside the
> `v3.24` block, which is four model versions behind the document that carries it — so the model
> version was never bumped, and a reader asking "when was §4.8 added?" was sent to a release
> whose date and issue list cannot contain it. A new model section is a model change: it gets its
> own block, and `tests/test_session_schema_3554.py` pins the block's version to the version the
> document itself declares (and pins it as the NEWEST block, so the misattribution cannot recur
> one header at a time).
>
> **Changelog v3.28 (2026-10-15 — issues #3998 + #2350 — the absent-raw `:Source` state recorded in §4.6, and per-end validity precision + the 3-state window end):**
>
> **A record of a decided rule, not a model change.** `tortoise/projection/entities.py` has written `s.rawState` / `s.rawStateAt` since #3998 (`36d3077fd`) and the §4.6 table had no row for either (measured on `origin/main` `c377fea26`: `rg -c rawState docs/ONTOLOGY.md` → 0). §4.6 now carries the row, and it encodes the owner's ruling of **2026-10-14 (Option A, stated on #3998)**: a **deletion is an act**, recorded durably as a marker **bounded by an expiry policy**; **`offline` / `access_revoked` are conditions, observed live, never stored**; and the marker carries the expiry policy. The row states the **read-time observation contract** (`raw_state.resolve_raw_availability`) and the precedence it enforces — a recorded act wins over any observation, so a probe can never un-delete a memory — so the next lane reads the placement axis and the contract instead of re-deriving them. This closes the S7 residual recorded as **#8474**.
>
> **An additive field layer on §4.7's window pair — no existing window is re-stamped and no
> parallel validity field is minted.** `validFromPrecision` / `validToPrecision` declare how
> precisely each end is known (`year` | `month` | `day`), and the end-only marker
> `validToPrecision = 'unknown'` closes a window whose end cannot be dated — the **3-state end**
> (`open` / `closed-at-known-date` / `closed-unknown`). A legacy bare-ISO window reads as `day`
> with no migration. The vocabulary, the ONE validator, and the shared read projection live in
> `tortoise/validity.py`; the marker is surfaced on the search/recall, assembly and
> `get_historical_knowledge` replies (§4.7, "Per-end precision and the 3-state end").
>
> **Changelog v3.27 (2026-10-14 — issue #7818 — the §4.7 coverage boundary, stated and left OPEN):**
>
> **A record of an undocumented rule, not a model change** — no field, marker or
> vocabulary moves. §4.7 stated no coverage rule for the query instant `t`, so two
> readings coexisted silently: the `validTo` row's prose (*"the old fact stops being
> true when the new one starts being true"*) describes a **half-open** `[vF, vT)`,
> while the only read path that answers *"what was true at `t`"* —
> `get_historical_knowledge`'s `_covers` — implements a **closed** `[vF, vT]`, the
> rule `commit_schema.validate_validity_window` declares and its #5374 agreement
> test pins (`t == vT` and a zero-length `[t, t]` cover). §4.7 now states the
> boundary and its consequence — a well-formed contiguous chain reports
> `status="ambiguous"` at the one shared instant — and records the choice between
> the two readings as **OPEN**, tracked at **#7818**. Two read-path contract defects
> are fixed alongside it: the `ambiguous` reply now carries an explicit `found`
> (True) instead of omitting the key, so a `.get("found")` consumer can no longer
> read two candidates as honest absence, and every reply carries a `status`
> (`"found"` | `"ambiguous"` | `"absent"`).
>
> **Changelog v3.26 (2026-10-14 — issue #7551 — the operator-label declared vocabulary is stated, and the write path consults the whole of it):**
>
> **A code/record alignment, not a model change** — no meaning, direction or vocabulary
> moves. §3.9 already said operators are *"`IMPL`, `NAND` (+ semantic label)"*, but the set
> `create_operator` checked a `label` against was the **pack relations alone**: every core
> predicate read as *undeclared*, so `supports` — this document's own evidence→claim meaning
> (§8) — returned the same `undeclared_relation` warning as an invented name. A lane with no
> reachable declared predicate therefore invented one (`measures`, ≈25 such edges). §3.9 now
> **states the declared vocabulary** — the mechanism pair ∪ the closed §8 semantics vocabulary
> ∪ every predicate an installed pack declares (`pack_registry.CORE_OPERATOR_LABELS`) — and
> the write path consults all three. **Warn-not-block is unchanged (#1934):** declaredness is
> what the check answers, not shape (the §8 reification table governs the latter), and a
> **retired** spelling (`opposes` / `produces` / `holds` / `funds`) deliberately keeps warning
> so the caller learns the canonical word. `measures` stays undeclared.
>
> **Changelog v3.25 (2026-10-13 — issue #5142 — the D10 code half's ONTOLOGY record: the `format` markers, the deferred node collapse, and the document `:Source` scoping):**
>
> **A record correction, not a model change** — no decision, vocabulary or semantics
> moves. What was missing was the *record* of facts already landed or already decided,
> found by the code review of PR #5127. Three gaps close here:
>
> - **§4.6/§4.7: the two `format` markers moved ⚠️ → ✅, and the `_SOURCE_HANDLED |=
>   format` fact, had no entry.** PR #5127 — the D10 code half, `294d5847e`, merged
>   2026-09-25 — flipped §4.6's field row and §4.7's matrix row because `format` moved
>   into `_SOURCE_HANDLED` (`tortoise/projection/entities.py`), and it touched no
>   changelog line: the document then asserted a landed code state with nothing saying
>   when or why it landed. Recorded here. ⚠️ **Read the rows' *"since D10 (v3.15)"* as
>   the MODEL's version, not the code's**: v3.15 is where §4.4 declares *a document is a
>   `:Source`*; the code half that flipped the markers is PR #5127.
> - **§4.4: the deferred node collapse is now stated, beside "a document is a
>   `:Source`", with its `OVERRIDES:` line.** D10 keeps **two** `:Source` nodes per
>   document — the document node (`url = <doc id>`) and the corpus `#205` provenance
>   Source (`url = source_url`) — and the **collapse is deliberately deferred**. The
>   reasoning lived only in `_upsert_document`'s docstring and the epic's test-design
>   doc, so §4.4 read as an invitation to merge the two nodes; the **`OVERRIDES:` line is
>   posted on #5013** and carried at §4.4.
> - **§4.6: the document `:Source` scoping is now stated at the row a reader trusts.**
>   §4.6 marks `sourceKind`/`contentHash`/`version` REQUIRED ✅, but a document `:Source`
>   is written by different paths (`_upsert_document` for the `DocumentCreated` fold, plus
>   the `objectType='Document'` event branch and the hosted `/v1/sessions` transcript MERGE)
>   and supplies them conditionally.
>   `contentHash` + `version` are written on the path that READS content (PR #5592 /
>   `700960943`), and **`sourceKind='document'` since #5082** (all three writers, CREATE-only,
>   #398) — so the note records which field is conditional on the read path instead of
>   leaving the absence quiet under the global "code may lag" caveat.
>
> **Changelog v3.23 (2026-10-10 — issues #7813 + #7853 — confidence propagates across all four epistemic labels):**
>
> - §5/§8: the point↔object and point↔event kind overlap is stated as the model,
>   not compatibility residue. The #7813 owner ruling is that **confidence (EP)
>   propagates across `:Point`, `:Subject`, `:Object` and `:Event`**. §5 now names
>   **both** overlapping event kinds (`decision` **and** `humanApproval`), and §8's
>   reification rule and its table row are widened from `Point↔Point` to the four
>   labels. The operator node itself stays `:Point {is_operator:true}`; only its
>   children/targets may carry any of the four labels.
> - §2/§3.1: the epistemic-target enumerations are widened to the four labels.
>   §2's Epistemic-layer row (BOTH its Entity and "How it works" cells) and the
>   Structural-vs-Epistemic table + Principle, and §3.1's heading and its
>   `IMPL`/`NAND` From→To cells.
> - §3.8: the `op: IMPL/NAND` row is widened to the four labels in BOTH its
>   From→To cell and its Meaning cell (the pre-#7813 Meaning said Point→Event was
>   **write-only in v1 with no EP propagation** — under #7813 an Event target is
>   epistemic and propagates). The departure is marked `OVERRIDES` at §8.
> - The write path admits `:Point`/`:Subject`/`:Object`/`:Event` operator
>   endpoints (`#7902`), so each declaration of a `:Subject`/`:Object` operator
>   endpoint is a live end-to-end shape.
>
> **Changelog v3.23 (2026-10-10 — issue #3644 — the §4.6 *Versioning* WINDOW half is implemented on `:Source`):**
> §4.6 declared the Source version window and `#5024` landed the *version-anchor*
> half (a hash transition journals a `SourceVersioned` record naming
> `previousContentHash`). The window half was *declared, never written*: no
> writer set `validFrom`/`validTo`/`expiredAt`, so *"the journal record that
> opens a new version closes the old one in the same act"* was an intention, not
> a recorded act. **Implemented now, exactly as §4.6 words it:** `create_source`
> mints the window instant **once**, on the same clock as `updatedAt`;
> `_upsert_source` writes the node's `validFrom` through the same hash-diff gate
> as `version`/`updatedAt` (create, stub completion, real transition — never a
> no-op re-check, never a hash-less write); and the `SourceVersioned` record
> carries **both** window facts — `validFrom` (the new version's open, the node's
> window start) and `previousValidTo` (the prior version's close), the **same
> instant by construction**, so the chain is exactly contiguous. **`previousValidTo`
> is record-only**: one node per `url`, the node holding the CURRENT version whose
> window is open (absent `validTo` IS the open end — Cypher cannot write NULL), so
> a prior version's close can only be a journal fact. An absent `validFrom` is an
> **open start** and is never synthesized at replay time (`$vf` is the recorded
> instant, never `coalesce($vf, $now)`), so every legacy journal line replays
> byte-identically to the source it was written from. §4.7's Source column moves
> `validFrom`/`validTo` ❌ → ⚠️ (§4.6 field table `❌` → `⚠️`), with the two
> different reasons stated in the † footnote. **Also not claimed, and deliberately
> so:** the invariant holds on the `create_source`/`_upsert_source` path only —
> `_upsert_document` and `_materialize_session_source` are further `:Source`
> `contentHash` writers that do **not** move the window, so a stamped source can
> be left with a present-but-stale start; extending the gate to them needs a
> minted instant that is also replayable (a separate clock/mint decision), is
> tracked on **#3644**, and is **pinned, not silenced**, by
> `tests/test_source_version_window_3644.py::test_pinned_gap__*`. **Not claimed, and deliberately so:**
> the node's `validTo`/`expiredAt` need a `:Source` REMOVAL path — that field's
> meaning is **#3590** S2's decision — and a caller-asserted valid-time start
> needs the inversion guards the Point window needed (#3980/#4021/#5358/#5360);
> `Subject`/`Object` windows remain ❌ (§4.2/§4.3).
>
> **Changelog v3.23 (2026-10-11 — issue #1423 — Subject status is projection-owned, and supersession reaches the Subject family):**
> §4.2's `status` cell recorded a **capability gap** ("projection-owned status is planned, NOT yet
> implemented on Subject", #2295) and the Subject family had no supersession path at all:
> `commit_ops.apply_supersessions` refused a record whose successor was a `:Subject` (the #1370
> warn-and-skip), so a replaced team/role/person stayed `live` and search-visible forever. Both are
> now built. `_upsert_subject` **seeds** `status` ON CREATE and `status` ∈ `_SUBJECT_HANDLED`, so the
> Object's #1350/#2194 clobber guard applies to Subjects too; the supersession write goes through the
> generic entity surface (`EntityMutated op="supersede"`, journaled with `status`/`supersededBy`/
> `supersededAt`), which the ONE `SET n += $state` arm replays in all four engines; and
> `commit_ops.SUBJECT_TERMINAL_STATUSES` excludes terminal Subjects from the four retrieval legs by
> default. §4.2's `status` row moves ⚠️ → ✅ and gains `supersededBy`/`supersededAt`. **No model
> change** — the Subject lifecycle vocabulary and the `superseded, never deleted` doctrine are
> unchanged; this is the declaration catching up to the build. (The Subject `validFrom`/`validTo`
> WINDOW is a separate row and stays ❌ — #1423 does not touch it.)
>
> **Changelog v3.22 (2026-10-10 — issue #7902 — the operator-endpoint WRITE path admits the four epistemic labels):**
> The owner ruling #7813 makes confidence propagate across :Point/:Subject/:Object/:Event. (#7853's
> read-widening branch is unmerged; on `main` the EP reads and the WRITE path are still Point/Event.)
> #7902 widens `create_operator`, `create_direct_edge` and the operator-dedup id sweep to the four
> labels (one declaration, `tortoise/live.py::EPISTEMIC_LABELS`), and widens the EP reads the write
> path depends on — `_affected_factors` Batches 1/2/3, `_affected_claims`/`_live_neighbors`, the
> `_load_cache`/`_flush_cache` node + message + back-message I/O, `_read_node`/`_write_node`,
> `invalidate_messages`, the `projection/edges.py` operator fold, and the sdk promotion/partial-absorb
> joins, so a newly-writable endpoint is not EP-inert in the writing process (the operator/direct edge
> is visible to the EP run and to `dream`'s affected-set traversal). **Not claimed, and deliberately
> so: the EP DIRTY MARKER is graph-persisted for `:Point` writers only.** `_mark_dirty`'s persist and
> zombie-classification queries, `_hydrate_dirty_roots`, `_sweep_dirty_roots` and
> `_prune_nonexistent_dirty_roots` all anchor `MATCH (n:Point)`, so a write whose endpoints are ALL
> non-`:Point` is EP-inert across the request/process boundary — and the write-triggered
> `dream(mode='local')` then returns an empty affected set. That is the residual split to **#7927**
> (the `:Point`-only epistemic surfaces outside the EP engine, which already names
> `analyze._bfs_select_operators`), extended there with the dirty-lifecycle sites, and it is **pinned,
> not silenced**, by `tests/test_7902_write_path_label_widening.py::test_pinned_gap__*`. Direct edges
> therefore connect any two plain epistemic nodes — **not** Point→Point only. #7853's branch converges
> on the same shared declaration.
>
> **#7925 then closed the INGEST half of that widening** (the boundary #7926 recorded rather than
> absorbed): `sdk._check_endpoints` (Phase 1) and `_check_endpoint_race` (Phase 2) still gated the
> DIRECT route on plain `:Point`, so `ingest()` refused a `(Subject)-[:IMPL]->(Object)` connection
> that `create_direct_edge` itself wrote — the validator was stricter than the primitive it calls.
> Both phases now read ONE declaration, `sdk._INGEST_ENDPOINT_LABELS` (≡ `EPISTEMIC_LABELS`), the
> same set the two write primitives accept; the `:Source` / operator-Point / not-addressed-by-`id`
> exclusions stand, and the endpoint-KIND gate (#8499) continues to choose the STRUCTURE
> (a Point-bearing pair is reified; Object↔Object and the other non-Point pairs keep the direct edge).
>
> ⚠️ **Three exclusions were WIDENED, not held** (measured against the merge-base `c7ae5c9ed`,
> which predates #8864/#8902 — the merge-key change below, so the holder rows are read against
> their post-#8864 meaning; fail-closed over-rejection where noted, and pinned by
> `tests/test_ingest_event_endpoint.py`):
>
> - an operator-shaped **entity item** is refused in both spellings — the top-level `is_operator`
>   AND `props: {is_operator: …}`, which the one-level read used to accept (no behaviour change in
>   the engine: the `props` spelling reaches the same `SET n += $extra` write);
> - an operator-shaped **merge target** is refused, and so is an operator-shaped same-name item
>   whose extra-props write taints it. The target is the node the WRITE lands on, not "any
>   holder": one carrier ⇒ the name merge lands on it (`ON MATCH`), while a name with 2+
>   carriers folds on the record's own `id` (#8864/#8902), so the item lands on the carrier that
>   already holds the deterministic `(label, name)` id, and MINTS its own node when none does —
>   the case where no holder axis applies. Within one bundle only the FIRST item naming a
>   `(label, name)` can mint, because every entity item writes that same deterministic id: a
>   later same-name item lands on it, so its declared status is dropped. A name-keyed merge also
>   ADOPTS the node that exists (rewriting its stored id to the deterministic one), so a bundle
>   ref and an external ref to that node's PRE-write id are the same endpoint, and a connection
>   endpoint still naming that pre-write id is refused in Phase 1 rather than dying in step 4;
> - the `gated` row-9 status read and Phase 2's draft default now read at the WRITE DOOR's fold
>   depth, so a double-wrapped `props: {props: {status: …}}` is refused / kept draft respectively —
>   previously the point could be born LIVE under `gated` (a fail-open, not an over-rejection).
>
> The operator-shaped exclusion is an **ingest admission rule, not a `create_operator` contract**:
> that primitive accepts an operator-shaped endpoint, and `weights.py` prices operator-targeting
> edges. `ingest()` refuses it because a bundle is a whole-graph write whose failure mode is a
> partial mutation. On the DIRECT route the same exclusion is the primitive's own contract
> (`create_direct_edge` refuses an operator endpoint outright), so nothing there is a candidate
> to reopen.
>
> **Changelog v3.22 (2026-10-10 — issue #2767 — `milestone` is a core EVENT kind, not an Object kind):**
> §5's event-kind vocabulary did not list `milestone`, while the `project-management` pack declared it
> as an `objectKind` and the miner emitted `event_kind="milestone"` — one bare name on three axes,
> which made a second pack declaring it fail the cross-pack `nearMisses` check. Owner ruling (on
> #2767, 2026-10-09): **use core → event** — a milestone is *reached* at a moment. §5 now lists
> `milestone` among the core event kinds, and `project-management` no longer declares it. **No new
> vocabulary:** the packs had the category wrong and core already dissolved it.
>
> **Changelog v3.22 (2026-10-09 — issue #7856 — a goal's achievement state is a separate axis):**
>
> - New field `goalState` (§4.1 Point props, §4.3 Object props): a goal's
>   **achievement** state, a CLOSED vocabulary (`met`, `active`, `blocked`,
>   `unmet`, `superseded`, `abandoned`, `guideline`) validated at the SDK write
>   boundary (`GOAL_STATE_VALUES`, `_sanitize_props`). It is **separate from
>   `status`** — the draft/live claim lifecycle; `status` says whether a node is
>   promoted for use, `goalState` says whether the goal is met. `None` clears.
> - A `goal`-kind **Point** created without an explicit status is now **born
>   live** (§5): a draft Point that is only ever a TARGET is EP-inert
>   (`create_operator` promotes only the SOURCE, #131) while `converged=True` is
>   still reported, so a goal that can never influence a verdict is no longer
>   creatable by default. The canonical representation of a goal remains an
>   **Object** (born live already); the born-live rule is the legacy-Point-leg
>   safety net. Under `promotion_policy='gated'` ingest still writes every
>   point — goal included — as `draft`.
>
> **Changelog v3.25 (2026-10-12 — issue #7852 — the four-value direction STORAGE vocabulary lands):**
> The Layer-1 direction is now stored in the model's four values — `->` (source→target),
> `<-` (target→source), `<->` (both ways), `-` (none: the connection exists and **no confidence
> transfers**) — on both write paths (`create_operator` → the operator node, `create_direct_edge` /
> the ingest contract → the edge) and interpreted by EP, the analyze BFS and the dedup lookup.
> The two legacy tokens remain **accepted and readable** (`unidirectional` ≡ `->`, `bidirectional` ≡
> `<->`); storage is **verbatim**, so **no data migration** is needed — existing rows keep the token
> they were written with and every reader normalizes through the shared `live.direction_flows`.
> The `semantics` chain now records the meaning's **model** direction directly, including `-` for the
> neutral meanings (`related`, `transacts`): previously the runtime could not store `-`, so those
> fell through to the mutual default and would have propagated confidence along an edge the model
> declares belief-free. `direction_basis` is unchanged (`explicit` / `semantics` / `default`), and
> the emission and payload examples below that still spell the legacy pair remain valid.
>
> **Changelog v3.24 (2026-10-12 — issue #7852 W1 — the Layer-2 `semantics` reaches the write path):**
> `create_operator` (SDK) and `tortoise_create_operator` (MCP) accept an additive, defaulted
> `semantics` input — the closed Layer-2 vocabulary. A declared meaning RESOLVES the direction (a
> one-way meaning records `unidirectional`, a mutual one `bidirectional`); the basis the resolution
> used is recorded on the operator as `direction_basis` — `explicit` (the caller stated a non-default
> direction), `semantics` (the declared Layer-2 meaning resolved it — the token names the LAYER that
> produced the value, never the Layer-3 `label` predicate, which is a different input), or `default`
> (nothing declared). The endpoint-kind step is a
> separate scoped change. An out-of-vocabulary word warns and the write proceeds — never refuses —
> and a retired word resolves to its canonical replacement. This is the chain step that had no way
> to run, so the direction no longer always falls through to the per-op_type default. The four-value
> **storage** vocabulary was unchanged at this step (the model's `-` mapped to no runtime value and
> `<-` was deliberately left unmapped rather than recorded as the opposite) — the migration landed in
> **v3.25** above.
>
> (The `:Session` capture-container declaration originally sat in this block; a new model section is
> a model change, so §4.8 moved to its own **v3.29** block above and this header is restored to the
> one issue that actually landed here.)
>
> **Changelog v3.22 (2026-10-11 — issue #7852 — the Layer-2 semantics vocabulary is closed, and validated):**
> §8 now states the semantics vocabulary as **the** canonical table — one list, with each value's
> recorded direction and its meaning — and the registry checks a pack's `relations[].semantics`
> against it, warning with the valid alternatives when a value is out of vocabulary, retired or
> missing (warn-not-block, W2). A relation declaration may carry **`nearMisses`**, mirroring
> `kindDefs`, resolved across loaded packs. The both-ways names state their direction
> (`mutuallySupportive`, `mutuallyExclusive`); the one-way names keep theirs (`addresses`, `supports`,
> `refutes`).
>
> **Changelog v3.21 (2026-10-09 — issues #7865 + #7813 + #7852 — direction is recorded, and comes from semantics):**
> §8 and §3.1 stated a blanket `default bidirectional` while the same document recorded a per-path
> policy and the code implemented a per-op_type canonicalization. **One statement replaces all three:**
> direction is **recorded on the write** — `->`, `<-`, `<->`, `-` — and **comes from the connection's
> semantics**. `-` means the connection exists and no confidence transfers along it. §8 now states
> **three** layers (mechanism + direction / semantics / predicate + tags). The §8 semantics table's
> direction column now states the recorded four values instead of a per-row default, and `produces`
> reads "the source created" — the event→artifact shape is the encouraged pattern, not a restriction.
>
> ✅ **Transition state RESOLVED (v3.25).** The four-value vocabulary is now the stored one:
> `create_operator`, `create_direct_edge`, the ingest contract and EP all accept and interpret
> `->` / `<-` / `<->` / `-`, with the two legacy tokens (`bidirectional` / `unidirectional`) still
> accepted and readable as aliases (`bidirectional` ≡ `<->`, `unidirectional` ≡ `->`), normalized at
> every read by `tortoise/live.py::direction_flows`. **No data migration was required:** storage is
> verbatim, so a row written before the migration keeps its token and is read correctly. **The write
> path reads the semantics and records the meaning's model direction verbatim** (basis in
> `direction_basis`). Payload examples below that still spell the legacy pair remain valid input —
> they are aliases, not a second vocabulary.
>
> **Changelog v3.20 (2026-09-29 — issue #5566 — the EP affected-set traversal is factor-bearing-only):**
>
> - `TortoiseEP._affected_claims` / `_live_neighbors` admitted a claim through **any**
>   edge onto an operator, so a structural predicate (`related`, `aboutSubject`,
>   `memberOf`, …) — or a reverse-only `IMPL` (the mitigation back-link
>   `(m)-[:IMPL]->(op)`) — pulled a factorless node into the run, where
>   `_update_claim_posterior` recomputed it as `Beta(1,1)` and **discarded its prior**.
>   The operator-mediated hops are now typed **and directed**
>   (`(n)<-[:IMPL|NAND]-(op)-[:IMPL|NAND]->(m)`): only operator **inputs** are admitted,
>   which are the relations `_affected_factors` turns into factors. **One residual
>   remains, and it is not reached through `related`:** a factor whose participating
>   inputs drop below two no-ops, so an *admitted* input can still be recomputed as
>   `Beta(1,1)` (`ep.py`, the KNOWN EXCEPTION noted at the affected-factor walk). The
>   §3.9 and §8 status notes are updated accordingly; `related` is now weight-free in
>   fact, not only by the #5025 decision.
> - `mitigate_operator`'s **idempotent** update branch now dirties the operator
>   (`_mark_dirty([mid, id])`), exactly as its CREATE branch does. With the hop now
>   factor-filtered, a mitigation-only dirty root no longer reaches the operator's
>   factor, so a re-mitigation whose strength changed would leave downstream
>   confidence unmoved on any graph whose `ep_dirty` flags are not journaled
>   (#5166). The root cause is closed in `_reverse_bfs_neighbors` itself: it matches
>   `(op)-[:IMPL|NAND]->(p)` **and** `(p)-[:IMPL|NAND]->(op)`, so a mitigation — the
>   SOURCE of `(mit)-[:IMPL]->(op)` — finds its operator, and ANY writer of a
>   strength reaches the operator's factor, not only the caller patched above.
>
> **Changelog v3.19 (2026-09-28, issue #3985 — a falsey-but-ORDERABLE stored `validFrom` is a real window start):**
>
> - §4.7 (`validTo`): the resolution branch and the read path now agree for every successor
>   start both can *order*. `_supersede_window_end` resolved with a truthiness test while
>   `_covers` gates on presence, so a stored `validFrom = 0` was a real epoch-0 start to the
>   read path (`[epoch 0, ∞)`) but was treated as undated by the write path, which stamped the
>   predecessor's `validTo` at the successor's `createdAt` — inside that window, so the
>   predecessor and the successor both covered and `restore_point_at` returned a two-candidate
>   `ambiguous` instead of the successor. The resolution now takes a present, **orderable**
>   start (`is not None` and `_created_sort_key(...)[0] == 0`), so `0`/`0.0` becomes the
>   predecessor's `validTo`; where it precedes the predecessor's own start the existing #4021
>   guard refuses the write rather than persisting an inverted window.
> - §4.7 (`validTo`): **narrows, and does not resolve,** the v3.13 sentence below. The
>   falsey-**and-unorderable** `""` still falls through to `createdAt`, so `write != read` for
>   `""` remains. Which of the two is intended — an OPEN window start or an ABSENT one — is an
>   owner decision over temporal semantics, not a predicate alignment, so it is left open and
>   tracked as **#6140** (deliberately not decided here; it is NOT #3982, which ruled on
>   date-only parsing — a different question).
> - Supersedes the v3.13 no-kwarg sentence's scope from "the falsey case" to "the
>   falsey-and-unorderable case", and supersedes v3.13's contrast that the **presence**
>   predicate is "the read path's … not the resolution branch's truthiness": the resolution
>   branch now ALSO gates on presence (plus the #5360 orderability conjunct), so that contrast no
>   longer holds.
>   This entry records only what the code now does. (The two v3.18 entries further below
>   are a pre-existing duplicated label — filed as **#7214**, not renumbered here.)
>
> **Changelog v3.18 (2026-09-27 — issue #5025, owner ruling — `related` is the neutral association link and carries no EP):**
>
> - §3.9: **`related` is defined.** It means *connected, and nothing more* — no
>   direction (symmetric), no chaining (non-transitive), and never a substitute for a
>   hierarchy relation (`hasPart` / `memberOf` / `reportsTo`). The shape follows the
>   SKOS Reference's associative link.
> - **It carries no epistemic weight, by decision.** Nothing that computes confidence
>   may traverse it — neither the support path (`IMPL`/`NAND`) nor the
>   source-credibility prior path (`_apply_source_inheritance`, which reads
>   `extractedFrom`). **Relevance is not expressed by this link; it is expressed on
>   the operator** (`IMPL`/`NAND`). The AIF scheme node (`RA-node`) is cited only as an
>   **illustrative** analogy for relevance-on-the-operator, and operator-less direct
>   `IMPL`/`NAND` edges also exist (§8).
> - Enforcement status is stated rather than implied: the three meanings are
>   **declarations** (`_VALID_EDGE_PREDICATES` is a flat membership set). What *is*
>   enforced is the **durability** half — `related` sits in **neither**
>   `DERIVABLE_STRUCTURAL_RELS` nor `SUPERSEDE_STRUCTURAL_RELS`, pinned by
>   `test_related_is_neutral_by_construction` (#5547). Wiring a producer requires
>   revisiting both sets first (#2489).
> - Precedent recorded: SKOS `skos:related` (W3C); ConceptNet `/r/RelatedTo` ("the
>   most general relation … can't determine what that relationship is"); and AIF's
>   scheme node, cited as an **illustrative** analogy for relevance-on-the-operator
>   only.
> - Known defect on the designated operator route, **as of 2026-09-27**: **#5566** — a
>   non-logical edge onto an operator pulled the node into the affected set, where its
>   prior was discarded (`Beta(1,1)`). The EP traversal was then unfiltered on relation,
>   so `related` was not yet weight-free in fact. **The traversal half of this is now
>   CLOSED** — the affected-set traversal is `IMPL`/`NAND`-filtered and direction-checked
>   as of v3.20 above, so a `related` edge can no longer pull a node in. The
>   belief-model half remains **owner-reserved** (DECISION-LEDGER §22), which is why
>   #5566 stays open.
>
> **Changelog v3.18 (2026-09-25, issue #4021 — the inverted predecessor window is refused):**
>
> - §4.7/§4.1 (`validTo`): the supersession end is now checked against the
>   **predecessor's own `validFrom`** before it is stamped. The resolution order is
>   unchanged (`valid_from` kwarg → successor `validFrom` → successor `createdAt`
>   → `now`), but a resolved end that sorts **strictly before** the predecessor's
>   start — same measure (`_created_sort_key`) and same `is not None` presence
>   predicate `restore_point_at`'s `_covers` uses — is refused with `ValueError`
>   **before any mutation**: no event journaled, no half-write. Equality is
>   well-formed (a zero-length predecessor window) and still supersedes. The
>   comparison is made only where **both** instants are orderable; a bound that is
>   present but **unorderable** names no instant and is not compared.
> - Why: **nothing on the write path read the predecessor's start**, so a
>   **backdated successor** persisted `validTo < validFrom`. An inverted window
>   satisfies `_covers` for **no** query instant, so `restore_point_at` reported
>   honest absence for the old fact at every instant — a silent, permanent
>   unreachability, with no error anywhere. This covers the **inverted**
>   direction only; the orderability residual (#5360) is closed on the WRITE path
>   by normalising an unorderable resolved bound to an orderable instant rather
>   than persisting it. The comparison still has TWO unorderable operands it
>   must not refuse on, and the supersession guard touches both: an unorderable
>   NUMERIC `valid_from` kwarg (the resolved end — the one route #5360 leaves
>   unnormalised, deliberately, because the guard measures the RESOLVED value
>   rather than the raw object; note this still leaves the predecessor's window
>   end unorderable, so `_covers` cannot order it — a residual #5360 does NOT
>   close), and an unparseable predecessor `validFrom`
>   (the comparison's other operand). Neither is compared — refusing on an
>   ordering-fallback artefact would make a point carrying a non-ISO start
>   impossible to supersede.
> - The MCP dry-run preview (`tortoise_supersede(dry_run=True)`) calls the same
>   helper, so it refuses a write the writer would refuse — a dry run that reports
>   a clean blast radius for a write that then raises is the fail-open direction
>   of the same defect.
> - **OVERRIDES:** the "be liberal / normalise the interval" default at the
>   supersession write — a silently inverted window (`validTo < validFrom`) is
>   unsatisfiable by every query instant while reporting honest absence, so the
>   write fails closed rather than persisting a corrupt interval. This is also a
>   deliberate narrowing of `supersede_point`'s **additive-only** promise ("no
>   behavior change for callers that don't pass the kwarg"): the input class whose
>   behaviour changes is the one that used to corrupt silently.
>
> **Changelog v3.17 (2026-09-24 — issue #4937, the F1 ruling recorded on #2552 — MITIGATES retires from the operator menu):**
>
> - §2: the operator KINDS are `IMPL`/`NAND` (+ declared labels). `MITIGATES`
>   leaves the generic operator menu: a **mitigation** is not a peer operator
>   but a Point that attaches to the IMPL/NAND operator bridge it damps
>   (`(op {is_operator:true})-[:mitigated_by]->(m)`, strength ∈ [0.10, 0.50],
>   `w_eff = w × (1 − strength)`, §3.9). An operator kind cannot express that —
>   it carries no strength and no bridge.
> - Code alignment: `sdk.create_operator` refuses `op_type="MITIGATES"` with an
>   explicit error naming `mitigate_operator` (the correct path), and the
>   generic label menu is `IMPL`/`NAND` (+ pack-declared relations). The
>   extractor/commit payload spelling `MITIGATES` (target + strength) is the
>   WIRE name of a bridge-attack record and is routed to the mitigation path
>   (`commit_ops.apply_payload_operators` → `mitigate_operator`), never to
>   `create_operator`.
> - Existing data: the retired entry was the built-in operator **label**
>   exemption (`label not in ("IMPL", "NAND", "MITIGATES")`); the `op_type`
>   allowlist already excluded `MITIGATES`, so `create_operator` with
>   `op_type="MITIGATES"` never created a node. Point-in-time measurement
>   (2026-09-24, the 9 reachable fleet FalkorDB stores / 5,131 graphs):
>   `MATCH (o:Point {is_operator:true}) WHERE o.op_type='MITIGATES'` → **0
>   hits** (the live mechanism is the `mitigated_by` edges the same sweep
>   found). The label-exemption removal is **warning-only** (warn-not-block):
>   an operator carrying `label='MITIGATES'` stays legal and readable, and the
>   change only stops a NEW one from being silently exempted. So **no migration
>   runs and no data is dropped** — the refusal is loud at the write boundary,
>   and the legacy PAYLOAD spelling keeps working.
> - **OVERRIDES:** the "be liberal in what you accept" default at the write
>   boundary — a second spelling of mitigation would make "why is this weaker?"
>   answerable two ways with the strength present in only one; the menu keeps a
>   single spelling and the mitigation attaches to the bridge it damps.
>
> **Changelog v3.16 (2026-09-24 — issues #2726 + #2727, meeting source kinds +
> object-kind alignment; original branch change dated 2026-09-09, renumbered from
> v3.11 on merge because main had taken v3.11 for #3263):**
>
> - §4.6/§5: sourceKind vocabulary gains `meeting_transcript` (raw, first-hand)
>   and `meeting_minutes` (structured, mediated) — the two meeting-capture
>   kinds. Both register **NEUTRAL** in `SOURCE_KIND_DEFAULTS` (precedent:
>   operational captures are neutral, like the connector kinds). The #398 tier
>   question — is a raw transcript first-hand evidence and are minutes a
>   mediated summary? — is deliberately **left open**: NEUTRAL changes no EP
>   inheritance and stays reversible via `register_source_kind_default`.
> - §4.6/§5: pack-declared `extraction.sourceTypes` now validate against the
>   registered source-kind registry (`KNOWN_SOURCE_TYPES ∪
>   SOURCE_KIND_DEFAULTS`, escape hatch unioned at the check) rather than a
>   narrower hardcoded list — a kind registered at runtime is a first-class
>   sourceKind for packs too (#2726). The operational captures `agentSession`
>   and `meeting_summary` moved from `file_indexer`'s import-time block into
>   `SOURCE_KIND_DEFAULTS`, so registry membership — and therefore pack
>   validation — no longer depends on `file_indexer`'s import order.
> - §1/§4.3/§5/§6 (code alignment + subclassability): `CANONICAL_OBJECT_KINDS`
>   (`tortoise/pack_registry.py`) gains `tag` + the commitment-state family
>   (`strategy`, `plan`, `goal`, `target`) so the runtime set, the extractor's
>   `CORE_OBJECT_KEYS`, §5, §6's core-subclass table, §1's parenthetical and
>   §4.3's `objectKind` row name the same object kinds; packs may now declare
>   `subclassOf` against any of them (#2727).
>   **Count correction on merge:** §5/§6/§1/§4.3 name **16** object kinds —
>   v3.15 (#5013) retired `document` from the Object vocabulary (a document is a
>   `:Source`, §4.4) and the resolutions below follow it. The code lag this note
>   used to record is now closed: the runtime constant (`CANONICAL_OBJECT_KINDS`
>   — 16 members) and `extractor_v2.CORE_OBJECT_KEYS` no longer carry
>   `document` (removed in `e5de6373c`, PR #5236 — the D10 code half tracked by
>   #5026).
>   The `subclassOf` PascalCase shape check is scoped to allow canonical
>   lowercase object kinds — superseding the R6 §1.1 "parent must be a core
>   PascalCase kind" contract (the `packs/agent-ops` `nearMisses: [standard]`
>   workaround remains valid and need not migrate).
>   **Migration note:** the five newly canonical names can no longer be declared
>   as bare `ontology.objectKinds` (the canonical-collision guard now fires);
>   packs that declared them must express the relationship via `subclassOf`
>   instead.
> - §5 note: the legacy Phase-2 entity stage (`tortoise/extractor.py
>   _OBJECT_KIND_VOCAB`) intentionally keeps a narrower 13-kind vocab —
>   `strategy`/`plan`/`goal`/`target` are extraction surfaces of
>   `extractor_v2.CORE_OBJECT_KEYS` (state-centric), so the legacy intersection
>   filter drops them from the prompt vocab and `_normalize_object_kind`
>   collapses any that still appear to `other` by design. Note added under §5's
>   Object Kind Vocabulary; pinned in tests.
>
> **Changelog v3.15 (2026-09-24, issue #5013 — a document is a `:Source`; sources are versioned):**
>
> - §4.4: **rewritten.** A document is a `:Source`, not an entity. The
>   `:Document` label and `objectKind: document` are retired; **`content` leaves
>   the graph**; **`doc_status` is retired** — liveness is a read of the entities
>   extracted from the source, never a stored field. **Supersedes the "Document is
>   an Object" model** in force from v3.0 through `PR #129`.
> - §4.4 + §6: the two classification axes are **kept and kept separate** —
>   `sourceKind` (what kind of source) and `documentKind` (what genre of
>   document). Neither absorbs the other.
> - §3.2: `aboutDocument` is **kept**; its target label moves to `:Source` and
>   its replay key becomes `url`. It is **not** merged into `aboutSource` — the
>   two differ in whether `rebuild_all` pass-2b resurrects them (`#2489`).
>   `Document` is removed as an edge source from the other `about*` predicates,
>   and one example that used `uses`→`:Document` is corrected to `:Object`
>   (`uses` is declared `Event → Object`). **(Edge rows: §3.2; the summary line:
>   §3.9.)**
> - §4.6: **source versioning stated.** Identity is `url`; `contentHash`
>   identifies a **version**; raw content is **append-only**; **extraction is
>   version-scoped**; `validFrom`/`validTo`/`expiredAt` become the version's
>   window; **supersession is additive and deferred until the replacement
>   exists**. `contentHash`'s role changes from an *idempotency anchor* to a
>   **version anchor**.
> - §4.7: the Document column is removed from both matrices; its temporal slots
>   are the Source column's, which gains the version window.
> - §6/§12: `document` is removed from the Object core-subclass list; the
>   `documentKind` vocabulary is the **genre axis** over `sourceKind: document`.
> - **Precedence:** `ONTOLOGY.md` (canonical) > `#5013` (the decision) >
>   `docs/architecture/STORAGE-ARCHITECTURE.md` +
>   `docs/architecture/EXTRACTOR-V4-ARCHITECTURE.md` (PR #5016) > the
>   implementing issue.
> - **Implementation status:** `#5026` (the label migration) **landed** — PR
>   #5127 merged 2026-09-25 (`294d5847e`): the `:Document` label is retired, and
>   the legacy spelling survives only as a deprecated alias whose writes route to
>   `:Source` keyed `url`. `#5024` **landed** — a content-changing re-fetch now
>   journals a `SourceVersioned` record naming the superseded `contentHash`, a
>   no-op re-fetch journals nothing, and a replay reproduces the node (the
>   per-field split is in `docs/durability-posture.md` → R2). ~~Still open: the
>   version **window** `validFrom`/`validTo`/`expiredAt`, which no writer sets
>   (**#3644**)~~ — **since v3.23 the `:Source` window half is implemented**
>   (`validFrom` on the node; `validFrom` + `previousValidTo` on the
>   `SourceVersioned` record), and what stays open is the node's
>   `validTo`/`expiredAt` (**#3590** S2, the removal-field decision); and
>   `#5038` (the version model). `#5121` **landed** — PR #8528 corrected the MCP
>   surface descriptions that still spoke of a `:Document` graph node (of the
>   advertised tools, `tortoise_index_files` and `tortoise_create_document`;
>   `tortoise_taxonomy`/`tortoise_ingest_corpus`/`tortoise_get` are retired names
>   served only by the warning shim) and re-cut the `config/surface-manifest.yml`
>   baseline — no tool was added, removed or renamed. **The D10 code half's own
>   residuals are named and open:** **`#5082` closed** — the document `:Source` now
>   writes `sourceKind='document'` (CREATE-only, #398), the field §4.6 marks REQUIRED;
>   the remaining caveat is the read-path-conditional `contentHash`, recorded at §4.6;
>   and `#5140` (the ten
>   residuals outside the declared B1–B6 threat surface, including three reproduced
>   P1s). **Landed:** `#5126` — `graph-scripts/backfill_embeddings.py` now targets
>   `:Source` (PR `#8420`).
>
> **Changelog v3.14 (2026-09-20, issue #4369 — the "claim" gloss is declared):**
>
> - §5: **"claim"** is declared as the sanctioned user-facing **gloss** for a logic-layer
>   Point (the asserted belief — the logic layer's canonical kind is `pointKind: statement`;
>   the legacy write kinds remain valid Point kinds). It is **not a distinct kind**: no `claim` type and no
>   `claim` pointKind, and no canonical node write value — the SDK's kind vocabulary is
>   deliberately open (an unrecognized kind is accepted with a warning), so this states the
>   vocabulary rule, not an enforced write rejection; word-carrying identifiers (the EP slot
>   `claim_id`, the pack-manifest `storeAs: claim` bucket) are untouched. The canonical
>   machine vocabulary is unchanged (Point / `statement`) — the declaration makes the
>   document's belief-node usages of the noun resolve against a declared term instead of an
>   accretion. **No rename** (decision option A): the ~775 `claim`/`claims` occurrences in
>   `tortoise/**/*.py` (measured 2026-09-20; identifiers and prose alike),
>   `tortoise/weights.py`'s single-source docstring and the shipped skill keep the word.
>
> **Changelog v3.13 (2026-09-18, issue #3980 — the `valid_from` kwarg precondition):**
>
> - §4.7/§4.1 (`validTo`): the resolution order is unchanged
>   (`valid_from` kwarg → successor `validFrom` → successor `createdAt` → `now`),
>   but the kwarg is now a **claim** rather than an unconditional input. When the
>   successor carries a stored `validFrom` the two must be **parseable**
>   timestamps naming the **same instant** (compared by instant via
>   `_created_sort_key` — the measure `restore_point_at`'s `_covers` uses), else
>   `supersede_point` raises `ValueError` **before any mutation**. The refusal
>   exists because a disagreeing kwarg silently broke contiguity in either
>   direction: an EARLIER kwarg left a **gap** (a query instant covered by
>   neither window, so `restore_point_at` reports honest absence for a period
>   that *was* covered) and a LATER kwarg left an **overlap** (two covering
>   candidates ⇒ every instant inside it reads `ambiguous`). The kwarg is the
>   **sole** source when the successor carries no stored `validFrom` (an
>   undated successor) **unless it names no instant** — an unparseable STRING
>   kwarg falls through to `createdAt`, then `now` (#5360). The comparison keys the
>   value the write **persists**, `str(valid_from)`, because a numeric epoch
>   parses as an instant but its `str()` does not — a distinction that decides
>   whether the predecessor's `validTo` is orderable by `_covers` at all.
>   A date-only value anchors to **UTC** midnight, so the guard's verdict for a
>   date-only-vs-offset-aware pair no longer follows the reader's host — the
>   host-dependence was the defect, not the contract (issue **#3982**, which owns
>   the date-only semantics decision; now resolved, with a zone-less date-TIME
>   still read locally). The guard's
>   **presence** predicate is also the read path's (`stored_vf is not None`), not
>   the resolution branch's truthiness: a falsey-but-present stored `validFrom`
>   is a real window start to `_covers` (`0` keys as the parseable epoch-0
>   instant), so a kwarg against it is refused rather than written unchecked.
>   The **no-kwarg** falsey case keeps the pre-existing truthiness fallback —
>   that residual read/write divergence is tracked in **#3985**. Deliberate
>   departure from the #1538 plan's unconditional "explicit `valid_from` kwarg
>   wins" pin — recorded on #1538.
>
> **Changelog v3.12 (2026-09-15, issue #3642 — declared temporal model):**
>
> - §4.7: rewritten as the canonical statement of the temporal model — two
>   orthogonal axes (valid time `validFrom`/`validTo`; transaction time
>   `createdAt`/`expiredAt`), supersession as a **third, separate fact**
>   (`supersededAt` on Object; `status='superseded'` on Point), one canonical
>   name per slot, Event's `startedAt`/`endedAt` declared a named alias of the
>   valid-time pair, and a per-type presence matrix. **Fixes the contradiction
>   with §4.5:** the old map's `createdAt` row mapped Event's record-creation to
>   `startedAt`; Event's transaction-time start is `capturedAt`.
> - §4.7 (correction): Point supersession is `status='superseded'` — the
>   `outdated` flag + `CORRECTS` edge are shared with `invalidate_point` and do
>   not distinguish the two. §4.7's `validFrom` start is ⚠️ — populated by the
>   date-carrying write paths only (hosted commit `when`; mining W-4 session
>   date); an **undated** session stamps no `validFrom` at all, so
>   **absent ⇒ open/unbounded start** (#3654 — the ingest wall clock is never
>   borrowed as a valid-time start), and `when` documented as the occurrence-date
>   input that fills `validFrom` on the commit path, not a second slot.
> - §4.7 (correction): the Document column carries explicit per-cell markers,
>   not "inherits Object" — Document inheritance of the Object column is
>   **conceptual** (`objectKind: document`); Documents carry `:Document` and not
>   `:Object`, so the Object-labelled supersession fold never reaches them and
>   supersession is unreachable for a Document.
> - §4.7/§4.1/§12 (correction): `validTo` is the successor's `validFrom` **only
>   when the successor carries one** — `supersede_point` falls back to the
>   successor's `createdAt`, then `now` (monotone, never a gap), so exact
>   contiguity holds only for a dated successor and an undated one **overlaps**
>   (the companion to the open-start ⚠️ above). The §4.7 start row no longer
>   claims `create_point`'s CREATE map writes only `createdAt`/`updatedAt` — the
>   base map seeds no `validFrom`; caller props (including `validFrom`) are
>   appended.
> - §4.1: `expiredAt` description split — transaction-time expiry (the record
>   stopped being current) is not "when a supersession/withdrawal terminated the
>   record"; supersession is a separate fact (`status='superseded'`) and both
>   can apply. Point `validFrom` split from `validTo` with `prov:generatedAtTime`
>   / `prov:invalidatedAtTime` and ⚠️ partial-coverage marking.
> - §4.2/§4.3/§4.6: `validFrom`/`validTo` + `expiredAt` declared (❌ — the model
>   is declared, not built; implementation tracked separately).
> - §4.4: Document declared to inherit the Object temporal fields conceptually
>   (no duplicate rows; no `:Object` label — see §4.7 †).
> - §4.5: `capturedAt` moved from planned(❌) to the declared transaction-time
>   start (⚠️ — written by the hosted capture/commit + session-index paths, not
>   yet on every Event write path); cross-references §4.7.
> - §12: temporal standards mapping added — `prov:generatedAtTime`/
>   `prov:invalidatedAtTime`, OWL-Time, and the Graphiti/Zep bi-temporal lineage.
> - §10.5/§3.1 (correction, sweep): the §10.5 design-decisions row still
>   described `outdated` as set only by supersession and gave a four-value
>   status list; the §3.1 `CORRECTS` row likewise called the shared edge a
>   supersession. Corrected to the explicit terminalizing writes
>   (`supersede_point` / `invalidate_point`) and §5's six-value vocabulary,
>   with `CORRECTS` framed as the shared replacement marker (§4.7 ‡).
>
> **Changelog v3.11 (2026-09-12, issue #3263 — provenance written by construction):**
>
> - §3.3: `extractedFrom` cardinality amended **`many→1` → `many→many`**. The
>   edge is written per source; a claim extracted from several sessions carries
>   one `extractedFrom` edge each, with no upper bound. (`create_point` now
>   infers `session:<session_id>` from the write context and accepts a sequence
>   of refs.)
> - §4.1 note: the scalar `Point.extractedFrom` node property is a query
>   convenience only — the **edges are authoritative**. It holds a string when a
>   single string is passed (including the inference path) and an **array**
>   whenever a sequence is passed, *even a one-element one*. Arrays are not
>   equality-matchable (`WHERE n.extractedFrom = '<url>'` will not hit them), so
>   exact-match callers must pass the scalar or traverse the edge.
> - §4.6: `session:<id>` Sources are minted with `sourceKind: agentSession`
>   (already the registered value — this removes the need for the in-place
>   upgrade `_materialize_session_source` performed). NOTE: `agentSession` is
>   still registered tier-neutral, so `inherited-from-source` calibration is
>   NOT yet satisfiable; assigning the tier is a calibration-policy decision,
>   tracked separately.
>
> **Changelog v3.10 (2026-09-05, #2238 dirty-hub salvage landing — Problem family):**
>
> - §5: registers core object kind `Problem` (deviation between actual and desired
>   state) + Problem-family note — dev `bug`/`incident` and product-strategy
>   `customerProblem` subclass it; `risk` is its potential/claim form (dev point kind).
> - §11.x (*Object Confidence — Compositional Projection*, a **proposed** section that
>   has not been added to this document): **proposed, not yet implemented** (the
>   compositional read path ships separately).
> - §1/§4.3/§6: core-subclass enumerations extended with `Problem`.
>
> **Changelog v3.9 (2026-09-02, issue #2101 / epic #2080 — §5 response-contract vocabulary, W4 why-layer DM-12):**
>
> - §5: new Response-Contract Vocabulary section — additive response-contract
>   labels (dig_deeper kinds/labels, why-block sections, conflict severity,
>   degraded_reason), NOT new entity kinds. Registered so the W4 why-block
>   assembly (tortoise/why.py) and the S6 contract test share one vocabulary
>   (S15 schema-correctness review prevents drift).
> - §5: conflict severity boundary pinned — `high` when the counter-claim's
>   persisted EP mean ≥ 0.6, else `medium` (repo-wide high-confidence bar,
>   analyze.py consensus pattern).
>
> **Changelog v3.8 (2026-08-13, issue #388 — connector Source nodes):**
>
> - §3.4: connector events (GitHub/Linear/Slack poll + webhook + entity paths)
>   now materialize Source nodes at the projection choke point (`_upsert_event`,
>   projection/entities.py) — `(Source {url})-[:references]->(Event {eventId})`
>   (+ `(Source)-[:references]->(Object {id})` on the GitHub entity path via an
>   explicit `sourceObjectId` field). Gate fires only on a registered connector
>   `sourceKind` or an explicit `sourceUrl` — never on bare `source` (mining
>   events stay excluded). `sourceKind` is set on CREATE only (#398 never-
>   overwrite contract: an existing Source's kind is authoritative on re-MERGE);
>   re-materialization does not bump `version` (idempotent re-poll).
> - §3.4/§5: `sourceKind` vocabulary gains `github_pr` (PR events — previously
>   mislabeled `github_issue`) and `linear_cycle` (cycles — previously mislabeled
>   `linear_card`); both register neutral in SOURCE_KIND_DEFAULTS (no EP
>   inheritance change).
> - §3.4: `Source.url` may be a container-scope string when no per-entity URL
>   exists (`slack:{channel}` on permalink failure, `linear:{team_key}` for
>   cycles) — deliberate non-URL fallback keying.
>
> **Changelog v3.6 (2026-08-11, epic #909 slice 3 — 13 ontology amendments, issue #948):**
> Registration only — no new design (plan §4.3, numbered exactly 13):
>
> 1. §4.5/§5: eventKind `AgentSession` (EXACT code spelling — capital A, sdk.py/session_indexer.py) + `sessionCaptured` declared an alias of the same concept — both remain valid kinds, no migration.
> 2. §4.5: `capturedAt` field (transaction time — bi-temporal capture).
> 3. §4.5: content-addressed Event ID (deterministic MERGE anchor for the agentSession Event).
> 4. §4.4: `story_arc` field registered (summary = short, story_arc = arc continuation).
> 5. §3.1: NAND direction policy — extraction-emitted NANDs default `unidirectional`; `bidirectional` only for explicit mutual restatement (SDK creation default stays bidirectional, #807).
> 6. §4.6/§5: `provenance_spans` Source property + `sourceKind: agentSession` value (credibility-tier inheritance keyed on sourceKind, #398).
> 7. §3.9: `mitigated_by` predicate registered (existing `mitigate_operator` edge — currently unregistered).
> 8. §3.4: `references` target extended — Source allowed (producer extension `link_source_to_entity`).
> 9. §5: `pointKind: event` registered (episodic turn Points — regex capture path, sdk.py:924).
> 10. §4.1: content-addressed Point ids (`pt_<sha>`) sanctioned as an id form (ULID preference retained).
> 11. §4.1: `c_cal` (calibrated confidence) + stored `quote` (≤200 chars provenance quote) registered.
> 12. §4.3: `passes_frequency_gate` registered on Object (S5 gate-result flag).
> 13. §4.1/§4.5/§4.6: `is_episodic` registered on Point/Event/Source — plus the `:Session` capture node (§4.5 note) (quota exemption discriminator; NOT on Object — plan §4.3 #13 entity set, review P2 PR #973).
>
> **Changelog v3.5 (2026-08-11, epic #898 — reification rule):**
>
> - §8: Reification rule added — an edge carries an operator only when it needs
>   mitigation (or is a Point↔Point support/contradict). Structural edges stay
>   plain and carry confidence as an edge attribute. IMPL/NAND may be direct
>   Point→Point (operator-less). Direction lives on the operator node when
>   present, else on the edge. EP note: operator-less edges read direction from
>   the edge and initialize edge messages directly.
>
> **Changelog v3.4 (2026-08-10, issue #690 — status vocabulary reconciliation):**
>
> - §5: Point status vocabulary upgraded from narrative note to canonical table
>   (six statuses: draft, live, retracted, superseded, outdated, archived).
>   Every status has a defined write path, allowed transitions, and EP semantics.
>   Parity decision: SDK + EventAPI + CLI share a single vocabulary
>   (`POINT_STATUS_VALUES` in `sdk.py`). `challenged` remains a derived
>   condition, not a stored status.
>
> **Changelog v3.2 (2026-08-07, issue #398 — Source credibility):**
>
> - §4.6/§3.4: Source `sourceKind` clarified — it is the extensible source TYPE
>   vocabulary (connectors write `github_issue`, `slack_message`, `linear_card`);
>   the T0–T4 credibility TIER is carried by `credibilityTier` (the property the
>   inheritance adapter reads). Tier-form values written into `sourceKind`
>   (`create_source(url, "T0")`) mirror to `credibilityTier` (dual-write).
> - §4.6: Source gains `reliability`/`reliabilityComponents`/`reliability_derived_at`
>   (documented derivation cache — see §11) and `sourceDate` (evidence-age clock).
> - §5: pointKind vocabulary gains `assessment` (agent source evaluations).
> - §10: recency-modulation decision log (per-field/per-sourceType decay deferred).
>
> > **Changelog v3.7 (2026-08-12, core hypothesis — state-centric model):**
>
> - §2: state-centric model block — the graph stores STATE (Objects + lifecycle
>   - derived confidence) + POINTS (the logic) + EVENTS (timeline incl.
>   decision-as-event); decisions are NOT first-class Points.
> - §5 (v3.8): extraction point kind = `statement` ONLY; `observation` removed
>   (anything can be called one) and `hypothesis` folded into confidence
>   semantics (a conjecture is a low-confidence statement) — both join the
>   legacy write kinds.
> - §5 (v3.7): Point kinds — extraction write kinds = statement/observation/hypothesis;
>   decision/vision/strategy/plan/goal/target/humanApproval/event marked LEGACY
>   (write-compat only). Object kinds gain the commitment-state family
>   (strategy/plan/goal/target). Event kinds gain `occurrence` + `turn`; the
>   decision-as-event semantics documented.
> - Pack-mapping item: product-strategy option pointKinds (useCase/userJourney/
>   jobToBeDone/valueProposition) → objectKinds.

---

## Per-field implementation status

The `Impl` column that used to sit in `ONTOLOGY.md`'s §4 field tables. It answers
*"is this field built?"* — a status question, and therefore this file's business
rather than the model's. Legend: ✅ built · ⚠️ partial · ❌ not built.

**Removed from the field tables on 2026-10-15** (owner approval tracked at #8745). The `Field`,
`Type`, `Required` and `Meaning` columns are unchanged; only the status column
moved.

### §4.1 Point

| Field | Impl |
|---|---|
| `id` | ✅ |
| `content` | ✅ |
| `pointKind` | ✅ |
| `is_operator` | ✅ |
| `op_type` | ✅ |
| `status` | ✅ |
| `confidence` | ⚠️ |
| `c_cal` | ❌ |
| `quote` | ⚠️ |
| `when` | ⚠️ |
| `authoredBy` | ✅ |
| `validFrom` | ⚠️ |
| `validTo` | ✅ |
| `expiredAt` | ✅ |
| `createdAt` / `updatedAt` | ✅ |
| `lastDreamedAt` | ✅ |
| `embedding` | ✅ |
| `speaker` | ✅ |
| `is_episodic` | ❌ |
| `goalState` | ✅ |

### §4.2 Subject

| Field | Impl |
|---|---|
| `id` | ✅ |
| `name` | ⚠️ |
| `subjectKind` | ✅ |
| `status` | ✅ |
| `supersededBy` / `supersededAt` | ✅ |
| `validFrom` / `validTo` | ❌ |
| `expiredAt` | ❌ |
| `createdAt` | ✅ |
| `updatedAt` | ❌ |

### §4.3 Object

| Field | Impl |
|---|---|
| `id` | ✅ |
| `name` | ⚠️ |
| `objectKind` | ✅ |
| `title` | ✅ |
| `status` | ✅ |
| `supersededAt` | ✅ |
| `supersededBy` | ✅ |
| `validFrom` / `validTo` | ❌ |
| `expiredAt` | ❌ |
| `createdAt` | ✅ |
| `updatedAt` | ❌ |
| `passes_frequency_gate` | ❌ |
| `goalState` | ✅ |

### §4.5 Event

| Field | Impl |
|---|---|
| `eventId` | ✅ |
| `eventKind` | ✅ |
| `format` | ✅ |
| `startedAt` / `endedAt` | ✅ |
| `capturedAt` | ⚠️ |
| `started_at` | ⚠️ |
| `subject` | ✅ |
| `object_name` / `object_type` | ✅ |
| `file_hash` | ✅ |
| `is_episodic` | ❌ |

### §4.6 Source

| Field | Impl |
|---|---|
| `url` | ✅ |
| `sourceKind` | ✅ |
| `credibilityTier` | ✅ |
| `contentHash` | ✅ |
| `title` | ⚠️ |
| `ingestedAt` | ✅ |
| `updatedAt` | ✅ |
| `validFrom` / `validTo` | ⚠️ |
| `expiredAt` | ❌ |
| `documentKind` | ⚠️ |
| `format` | ✅ |
| `externalId` | ⚠️ |
| `sourceDate` | ⚠️ |
| `provenance_spans` | ❌ |
| `is_episodic` | ❌ |
| `version` | ✅ |
| `rawState` / `rawStateAt` | ✅ |
| `topics` | ✅ |
| `summary` | ✅ |
| `sessionId` | ✅ |
| `eventId` | ✅ |
| `story_arc` | ❌ |
| `sourcePath` | ✅ |
| `needs_extraction` | ✅ |
| `_searchText` | ✅ |
| `reliability` | ⚠️ |
| `reliabilityComponents` | ⚠️ |
| `reliability_derived_at` | ⚠️ |

---

## Body status-notes removed from `ONTOLOGY.md` (2026-10-15, #8745)

Implementation-status sentences that sat inside the model's body prose. The
model rule each one qualified is kept in `ONTOLOGY.md`; only the status half
moved here.

| Where | Removed |
|---|---|
| §3.1 `CORRECTS` row | "edge disposition is **restatement-scoped (the design was `#2421`, CLOSED `COMPLETED`)** … v1 still transfers, the triage is not yet implemented and has no open tracker" |
| §3.1 supersession semantics | "(#2421 — the design is CLOSED `COMPLETED`; the per-edge triage is NOT yet implemented and has no open tracker)" |
| §3.1 deterministic policy | "*Implementation status:* `supersede_point` currently performs the legacy universal transfer … the design was #2421 (CLOSED `COMPLETED`) and it has no open tracker." |
| §3.1 direction flag | "The direct-edge and ingest paths still *source* the direction from `op_type` rather than `semantics` — a separate gap from this storage vocabulary, tracked as `#7852` (`#7813` is CLOSED `COMPLETED`)." |
| Lifecycle table, `superseded` row | "(#2421 — the design, CLOSED `COMPLETED`: semantic edges are to be triaged per-edge … that triage is not yet implemented and has no open tracker)" |
| §8 direction note | "(Stored and interpreted on every path since v3.25; the legacy `bidirectional` / `unidirectional` tokens remain accepted and readable aliases — see the *Transition state* note in the changelog.)" |
| §10.5 direction-aware EP note | "(today's shipped code reads the semantics on the operator write path … `create_direct_edge` and the ingest path still resolve by `op_type`. See the *Transition state* note — it covers the v3.25 **storage** transition; the direction-*sourcing* gap is separate and tracked as `#7852` (`#7813` is CLOSED `COMPLETED`).)" |
| §4.2 Subject `validFrom` / `validTo` | "; not yet written by `_upsert_subject`" — the *"declared §4.7, #3642"* lead-in stays in the model. |
| §4.3 Object `validFrom` / `validTo` | "; not yet written by `_upsert_object`" — the *"declared §4.7, #3642"* lead-in stays in the model. |
| §3.6 edge table, `participatesIn` row | "⚠️ spec-only — no producer yet, tracked in issue #7884" — a producer exists: the event write path auto-creates the edge from the event's `participants`, falling back to the event's `subject` when no explicit list is given (`projection/entities.py:6319`, the `#212` auto-create, CLOSED `COMPLETED`). The cited `#7884` is a merged PR about hosted lifespan warm-up, not this predicate. |
| §3.2 Session/aboutObject note, closing sentence | "`aboutSubject` has no producer here: … the capture entity model mints Objects, not Subjects." — the capture spine routes §5 Subject kinds to the `:Subject` label and binds Points with `bind_point_subjects` (`#4934`, CLOSED `COMPLETED`), which `tortoise/subject_binding.py` declares the only confidence-gated `aboutSubject` producer. |

The table lists the status-notes taken out of the model body, not every line the
split moved — the complete text of the split is the commit that made it. Each
row's *Where* names the section the quoted text was in *before* the removal.

---

## §4.7 — a validity start that names no instant (#6140, 2026-10-19)

The read path and the write path disagreed about a stored `validFrom` that names no instant. The
read path (`get_historical_knowledge`'s `_covers`) gated the start on presence alone and then
ORDERED the value, so an empty value keyed after every parseable instant and the window covered
nothing: a dated query answered `status="absent"` for a claim genuinely in force. The write path
already treated the value as absent.

Ruling (owner, 2026-10-11): *"A and C (c should be a warning)"* —

- **A** — a start that names no instant means **no start recorded**, so the window is unbounded
  below. The read path now requires ORDERABILITY before a start bounds anything, which is the same
  answer the write path gave.
- **C** — the write boundary **warns** when a caller supplies such a value, and stores it: a
  warning, never a refusal, because a refusal would make a legacy point impossible to update or
  supersede until its window was repaired.

**OVERRIDES:** the comparable agent-memory products surveyed for this decision (Zep/Graphiti, Mem0,
Cognee) fall back to the record's creation time when a validity start is missing — we do not,
because §4.7 already forbids inventing a start from the write clock. Reading B was put to the owner
as a reopen of that rule and refused.

The model rule this settled is in §4.7; this entry is the record of how it got there. Two residuals
of the same family were filed rather than absorbed: an unparseable start still reported
`valid_from_precision: "day"` on the read surfaces (that residual is now **closed by #9201**,
which requires orderability before the legacy `day` default applies — a caller-declared token
still wins; #2350 carries the field semantics),
and a present-but-unparseable `validTo` covers every later instant while still reporting
`end_state: "known"` (#9202, the END side, untouched by this ruling).

---

## §4.7 — the END's coverage gate, and the flag that is still open (#9202, coverage half, 2026-10-20)

The recorded reading for an unorderable `validTo` — *"covers every later instant"* — was true only
when the QUERY string parsed. `get_historical_knowledge`'s `_covers` gated the START arm on
orderability (#6140) but ordered the END key unconditionally, and an unorderable end and an
unparseable probe both bucket as `(1, <text>)`, so the comparison fell through to the TEXT: a stored
`validTo="TBD"` **excluded** probe `"zzz"` (which sorts after `"TBD"`) while covering `"AAA"` and
every dated probe, and an empty end sorted before every **unparseable** probe. The two shapes were
broken differently, and neither excluded a dated query — bucket `(1, "")` sorts after every
parseable instant. One stored window answered `absent` for one junk probe and `found` for another.

What changed: the END arm now requires the END to name an instant before it bounds anything — the
same rule §4.7 already states for this value on the write side (*"an unorderable bound … names no
instant, so a refusal would rest on a lexicographic accident rather than a comparison"*). The gate is
orderability of the **END alone**: a parseable end still excludes an unparseable probe, which is the
pre-existing pinned reading and is deliberately left as it is.

What did NOT change, and is still a question: `end_state` for a present-but-un-datable end still
reads `known`, so the reply keeps asserting the end is dated while the window covers every instant.
That is the **flag half** of #9202 and it is an OPEN OWNER DECISION — #6140 ruled on the start only,
and the three documents that record the END side as Daniel's call (`docs/ONTOLOGY.md` §4.7,
`docs/product/mcp-sdk-surface.md`, the `#2350` pin in `tests/test_2350_validity_precision.py`) are
unchanged in that respect. The options put to him there (report `END_OPEN` / `END_UNKNOWN` /
flag the stored bound separately) are untouched by this entry.

Pinned by `tests/test_validity_windows.py`
(`test_an_end_naming_no_instant_bounds_no_instant_even_for_an_unparseable_probe`, parametrized over
the `"TBD"` and `""` shapes because they were broken differently).

---

## §4.7 — the write door says what an un-datable END means (#9202, write-door half, 2026-10-24)

**Build record only. The model is unchanged and the END's reported state is still the owner's
call** (§4.7: *"Whether that state should instead read `unknown` / `open` is #9202's owner decision
and is NOT settled by the gate"*).

The #6140 ruling (`"A and C (c should be a warning)"`) wired a write-door warning for ONE side of the
window: `sdk._refuse_inverted_point_window` told a caller that a supplied `validFrom` names no
instant, and said nothing about a supplied `validTo`. So the identical caller mistake was announced on
one end and wordless on the other, and the silent end is the more consequential one — the value is
stored verbatim, bounds nothing, and the reply then reports `end_state: "known"` for it.

What changed: that helper is generalised to `_warn_unorderable_caller_bound(prop, bound)` and fires for
both ends on the same gate (`_created_sort_key(bound)[0] == 0` — the measure `_covers`,
`validity.effective_precision` and the inversion guard order with, so the warning cannot disagree with
the read path about what an instant is). The END carries its own text: the window is UNBOUNDED
**above**, and a caller meaning *known-but-undatable* is steered to the declared
`validToPrecision="unknown"` mechanism (on an update that requires an explicit `validTo=None`, because
omitting the key keeps the stored value). A warning, never a refusal, and the value is stored
verbatim — the #6140 shape.

**Scope, stated because a build record that over-claims is worse than none.** The claim is exactly
*two caller-prop Point doors*: `create_point` and `update_point`, both through
`sdk._refuse_inverted_point_window`. It is NOT "no end can be stored wordlessly":

- `update_entity`'s Point arms write caller props (including `validTo`) with no lifecycle guard and no
  window guard — the same live route recorded by `docs/ONTOLOGY.md`'s Point Status Vocabulary entry
  (§5): *"the unguarded `update_entity` Point arms above remain a live route to the same window
  (#9649)"*. Tracked as **#9649**.
- `supersede_point` persists the predecessor's end from its resolution chain, including the ONE
  deliberate exemption in the `validTo` row of `docs/ONTOLOGY.md` §4.1 Point — a NUMERIC `valid_from`
  kwarg, `str()`-ed and left unorderable (`sdk._supersede_window_end`). That path is not a caller
  `validTo` write and does not warn; it is not in scope here.

What did NOT change: coverage (already ruled — a bound that names no instant is not a bound, #9408),
`end_state`, every read surface, and the stored values of records written before this change. A log
line has no persisted meaning to migrate, so no rescan or read-time rule applies: a record carrying an
unparseable end keeps reading exactly as it does today, and the reserved question covers it unchanged.

Two residuals recorded rather than absorbed:

- **The warning fires before `update_point`'s lifecycle guard** (#2498 / #7819). An update of a
  TERMINAL point therefore prints the value advice and is then refused for terminality. ⚠️ The advice
  is executable only while the claim is NON-terminal (live / draft): `_assert_lifecycle_guard` refuses
  every prop in `_TEMPORAL_RESTAMP_PROPS` — `validTo` included — on every terminal status, and that is
  pinned (`tests/test_lifecycle_guards.py`
  ::`test_update_point_refuses_a_window_on_every_terminal_status`, parametrized over the statuses
  including `superseded` and `retracted`). Superseding or retracting does NOT unlock the repair — the
  only post-terminalisation route is the unguarded `update_entity` arm listed above (#9649). The
  ordering itself is pre-existing and shared with the start arm; it is not reshaped here, because
  moving the window guard past the lifecycle guard would change which refusal a caller with both
  problems receives.
- **`docs/ONTOLOGY.md` §4.7's END paragraph still does not say the write door warns** — it says the END
  agrees on the gate and differs only on the state, which is true of the READ and silent about the
  write. That file carries its own rule (*"no modification … without explicit approval of the exact
  changes by Daniel Ospina"*), so the one sentence that would align it waits on that approval; this
  entry is the record until then.

Pinned by `tests/test_validity_windows.py`
(`test_an_unorderable_valid_to_warns_at_the_write_boundary` — an 11-row value matrix, and
`test_the_end_warning_is_scoped_like_the_start_warning` — caller-value-only, update leg, dedup
re-entry once).

⚠️ **Superseded in time order by the 2026-10-26 entry at the top of this file.** Its two load-bearing
claims are the two the owner reversed there: the END now reads `end_state: "unknown"` (settled, not the
owner's open call), and a caller end that declares no date is **shaped**, while one that attempts an
instant and fails is **refused** — no longer "stored verbatim, merely warned about". This entry stands as
the record of what was true on 2026-10-24; it is not rewritten.

---

## Migrated from `ONTOLOGY.md` (#15733) — decision history and build records

Moved verbatim out of `docs/ONTOLOGY.md` when it was refactored into a model-only specification: rationale, superseded rulings, dated status notes and per-writer build records that had accumulated inline in the canonical model. The model itself lives in `docs/ONTOLOGY.md`.

### `related` — the #5566 breach that undercut its neutrality

> ⛔ **"Carries no epistemic weight" — the decision held, and the breach that
> undercut it is now closed (#5566).** The EP affected-set traversal was unfiltered
> on relation (`ep.py` `_affected_claims` / `_live_neighbors`), so a `related` edge
> landing on an operator *did* reach `_update_claim_posterior`, which recomputed that
> node as `Beta(1,1)` and **discarded its prior**. The operator-mediated hops are now
> **factor-bearing-only**: typed `IMPL|NAND` *and* directed
> (`(n)<-[r:IMPL|NAND]-(op)-[r2:IMPL|NAND]->(m)`), so only operator **inputs** — the
> relations `_affected_factors` actually turns into factors — are admitted. Neither a
> structural predicate (`related`, `aboutSubject`, `memberOf`, …) nor a reverse-only
> `IMPL` (the mitigation back-link `(m)-[:IMPL]->(op)`) can admit a claim. `related`
> therefore **cannot** change a belief number, in fact as well as by decision. Pinned
> by `tests/test_ep_local_395.py::test_ac3_max_hops_none_both_impls_and_run_contract`.
> *(The owner reservation on the belief model proper — DECISION-LEDGER §22 — stands;
> this change only brings the traversal into line with the #5025 decision in `docs/ONTOLOGY.md` §3.9.)*

### Mitigation modulator — #2315 graded dampener and its #14936 replacement

> **Hard rule (#2315, pinned 2026-09-07):** a `mitigated_by` edge can ONLY
> originate from an `is_operator:true` Point. `mitigate_operator` is the
> SINGLE writer gate and enforces it (raises on non-operators); generic
> `create_edge` cannot write the predicate (its allowlist is the §3.9 set
> in `docs/ONTOLOGY.md`, which excludes `mitigated_by`); rebuild/commit paths route through
> `mitigate_operator`. A raw graph write that attaches `mitigated_by` to a
> non-operator violates the ontology — no EP factor ever reads it (factor
> extraction addresses operators only), so such an edge would be dead
> structure.
>
> **Modulator semantics (#14936, owner ruling 2026-12-09 — SUPERSEDING the
> #2315 graded-dampener band):** a mitigation is a signed **modulator** of the
> operator's relevance, and `w_eff = w × m` in `compute_operator_weight`
> (`tortoise/weights.py` is still the single source of the convention, and §8 still
> has the operator-mediated (op-123) mitigation-anchor diagram). Baseline
> **`m = 1.0` is EXACTLY neutral**; `m < 1` lowers the link's relevance and
> `m > 1` raises it.
>
> ```text
> charge='decrease'   slight ×0.80 · moderate ×0.625 · strong ×0.50 · decisive ×0.10
> charge='increase'   slight ×1.25 · moderate ×1.60  · strong ×2.00 · decisive — REFUSED
> ```
>
> The declared pair is stored as `mitigation_charge` / `mitigation_magnitude`;
> the ladder is GEOMETRIC so equal grades are equal and opposite in log space
> (±0.223 / ±0.470 / ±0.693). The extremes are ASYMMETRIC ON PURPOSE — relevance
> has a floor (zero bearing) and no ceiling above "fully bearing", so
> `increase × decisive` has **no valid cell** and the write doors REFUSE it rather
> than letting a formula return the strongest possible down-shift to a caller who
> asked for up. The effect is applied AFTER the structural derivation and its
> clamp, then re-clamped to the band-expanded ceiling (#14936's blocking defect:
> `NAND_BASE_WEIGHT × 2.0 = 16.0` already exceeded that ceiling, so a boost
> applied inside the structural product was a silent no-op at the top of the
> range). Several mitigations on one operator never stack: the strongest
> DISPLACEMENT (`max |ln m|`) governs, and on a tie the down side wins.
>
> ⛔ **WHY THE OLD BAND WAS REPLACED.** The #2315 decision of 2026-09-07 declared
> a GRADED DAMPENER — `mitigation_strength ∈ [0.10, 0.50]`, `w_eff = w × (1 −
> strength)` — with the note *">0.50 would invert the claim — use NAND"*. That
> band could say "somewhat less relevant" and nothing else: it could not say
> *irrelevant* (≈0) and could not say *especially relevant* (>1). Two claims can
> both be true and still be irrelevant to each other, so **relevance is its own
> axis** and needs both directions. The "use NAND instead" clause was answering a
> different question — whether the two claims contradict — and is now struck from
> this section: a mitigation never refutes and never contradicts (that remains
> NAND's job), it moves how much the connection BEARS on the matter.
>
> **Legacy rows are migrated, never reinterpreted silently.** A pre-#14936
> `mitigation_strength` still reads as `decrease` at the nearest ladder step —
> `s ≤ 0.293 ⇒ slight`, `≤ 0.441 ⇒ moderate`, else `strong`, and never `decisive`
> — the thresholds being the geometric midpoints of the adjacent steps on the old
> strength scale. A row whose declared grade came from that mapping keeps the raw
> number as `legacy_strength`; a new write that declares a charge+pair also stores
> the number as the DERIVED down-only projection of the pair, so a strength-only
> reader can never mistake a boost for a dampening.
>
> ⚠️ **This is a LIVE belief shift on rows already in a graph, not only on new
> writes — stated here so nobody meets it downstream as a surprise.** The ladder
> is four steps where the old band was a continuum, so every stored
> `mitigation_strength` is re-graded the moment this reads it: `0.10` prices
> ×0.80 where it priced ×0.90, `0.30` prices ×0.625 where it priced ×0.70, and
> only `0.50` is unchanged (×0.50 = `strong`). The MCP door's own default moves
> with it: a `mitigate` carrying no declaration used to mean ×0.50 and now means
> `decrease × moderate` (×0.625). The two spellings of one declaration are
> priced by the SAME rule, attenuation included: ε (the mitigating premise's
> own confidence, `clamp(2 × confidence, 0, 1)`) scales a legacy
> `mitigation_strength` exactly as it scales a declared pair, so a doubted
> reason shrinks toward neutral and a REFUTED one is exactly neutral from both
> spellings. That is what makes
> `tools/migrate_mitigation_ladder.py` invisible to EP at EVERY confidence
> (not merely at neutral): it records the grade a row already resolves to, it
> does not re-price it. No migration is run, and none is required —
> the number is not rewritten, its READING is what changed — but resolved EP
> weights on already-written mitigations move, so a caller comparing weights
> across the change is comparing two different readings of the same row.
> The declaration is NOT how true the reason is and is NOT fused into the
> mitigation point's own Beta prior (#2199 decision 3); the mitigation's
> confidence is read only as the attenuation scale on its own declared effect
> (§2 State-centric model in `docs/ONTOLOGY.md`, which is where the "contributes
> no confidence of its own" rule is stated and kept).

### Value shapes — the percent status note and `asOf` retirement

> **Historical status note (2026-11-11, #11915):** The original §4.1 Values clause
> read *"Percent, ratio, duration and quantity are declared value shapes with no
> storing implementation yet."* In #11915, **percent** gained a storing shape
> (`tortoise/percent.py` — `basisPoints` int 0–10000, plus `verbatim` only where
> the value came from prose, validated at the SDK's props intake and at the
> journal-payload seam exactly as `money` is). In v3.44 (#15733) §4.1 was updated
> to state that directly while keeping ratio, duration and quantity as the shapes
> still without a storing implementation.
>
> **`asOf` retirement (#11827):** A value carries no temporal slot of its own —
> its instant is the carrier's valid-time start (`when`/`validFrom` on a Point,
> `startedAt` on an Event); `asOf` was retired for this reason.

### A document is a `:Source` — why the two nodes stay two nodes

**A document is a `:Source` — and it stays TWO nodes (`#5142`).** D10 preserves node
TOPOLOGY: the document node (`url = <document id>`) remains **distinct** from the corpus
`#205` provenance Source (`url = source_url`). **The collapse is deliberately DEFERRED, not
done** — merging the two turns the `(corpus Source)-[:references]->(document Source)` edge
into a dropped self-loop, and the index-completeness gate's `edge` clause then reports every
doc unit **incomplete forever**. Read *"a document is a `:Source`"* as **a label and a field
model**, never as an invitation to merge the two nodes. The reasoning is pinned in
`tortoise/projection/entities.py::_upsert_document` and in the epic's test-design doc
(`docs/epics/2026-09-24-5088-d10-fold/01-test-design.md`, the *Idempotency* clause).

### Event status — the corrected-clause status note (#15691)

> ⚠️ **Status note on `docs/ONTOLOGY.md` §4.5 (2026-12-09):** The closing requirement
> in §4.5 — *"Correcting content that changes what the record supports marks the
> belief network for recalculation"* — is the **target state, not the behaviour**:
> a content correction lands on `_update_entity`, and that door never calls
> `_mark_dirty`, so belief that depended on what the record said is left unmarked.
> `tortoise/ep.py`'s `SCENARIO_DOES_NOT_INVALIDATE_ON` states the same limit for
> the props door as a measured one. Filed as **#15691**. The approved sentence
> remains verbatim in `docs/ONTOLOGY.md` §4.5 as target state; this status note
> records the implementation gap.

### `:Session` retrofit — the recorded honest gaps

The #3554 (D9) retrofit audit (`tortoise/session_schema.py::audit_session_retrofit`,
reached via `tools/session_retrofit_audit.py retrofit`) quantifies three
divergences on existing graphs. In all three the **decision is to record the
gap, not to rewrite the stored record** — the reasons live in
`RETROFIT_VERDICTS`, and are summarised here so the decision has a canonical
doc home:

- **`turn_count` shortfall under `capture_ok = true`** — `capture_ok` is the
  **extraction-attempt** outcome, never a store-integrity flag. Rewriting it to
  `false` would re-label a store loss as an extraction failure and arm the #2335
  TRUE-retry gate, so the next same-session POST re-runs extraction and can mint
  duplicate claims. The shortfall is derivable from graph truth (stored
  `turn_count` vs the Session's live episodic turn members), which is what the
  audit reads. **Recorded gap.**
- **`capture_ok` pre/post-verification-read ordering** — the hosted lane
  computes `capture_ok` AFTER the post-write verification read (and downgrades
  on `skipped`); the SDK lane computes it BEFORE. No writer stamps which lane
  computed it (`harness` is written by both, `capture_extractor` names the
  extractor, and `machine_id`/`model` are hosted-claimed, not lane markers), so
  per-record retro-attribution is **not possible**. The class is bounded rather
  than invented: both lanes compute the same `ok` and the hosted lane can only
  be equal or more pessimistic, so only `capture_ok = true` records could
  differ from a re-computation. **Recorded gap.**
- **`entity_links_created` under-count** — the counter is non-monotone by
  construction: the capture-time pass writes this capture's numbers and the
  index-completion re-link (`_relink_sessions_after_index`) overwrites them with
  that run's, so a session can hold more `aboutObject` edges than the counter
  records. The counter is per-run **evidence**; rewriting it to the live edge
  count would destroy what the runs reported. The audit compares the recorded
  counter against the live edge count and reports the per-session under-count.
  **Recorded gap.**
- **`turn_count` with no turn member at all — the store, not a shortfall
  (#10000)** — after `#10011` the capture writer stores a turn's text and
  vector in the **record** and writes **no turn node** whenever the record can
  hold them, so on an armed deployment `turn_count` is truth about Postgres and
  the graph has no episodic turn member to compare it against. A session with
  **zero** turn nodes is therefore **ambiguous graph-side** — a correctly-stored
  armed capture, or a genuine loss — and no query the graph can answer
  separates them. Such sessions are reported in their own `turns_record_held`
  bucket with `retro_quantifiable: False` (ids included, so the record can be
  asked) rather than as a shortfall: the shortfall class is what a
  retrofit/backfill acts on, and counting every armed capture into it would
  read as a mandate to write the transcript back into the graph — the placement
  §9.1/D1 of `STORAGE-ARCHITECTURE.md` forbids. Only the **partial** shortfall
  (`0 < stored turns < turn_count`, which the graph does witness) stays in the
  short class. **Not graph-quantifiable.**

Each verdict's `where_recorded` field in `RETROFIT_VERDICTS` points at `docs/ONTOLOGY.md` §4.8
and at the `#3554 amendment` in
`docs/plans/2026-08-25-1714-memory-capture-onboarding.md`.

### Goal state — the `guideline` removal status note

> **Status note (2026-11-17, owner-approved — #11824):** `guideline` was
> **removed** from `goalState`. The owner's #6792 form ruling is **not
> withdrawn**; it is reassigned — whether a goal is directional with no
> pass/fail is a question about **priority**, not achievement, and priority has
> no design yet. So `<10 min of CI` is still a legitimate commitment to make; it
> is simply no longer expressed as a `goalState` word. The two must not be conflated:
> a goal that reads `status='met'` is a lifecycle violation, and `goalState` is never
> `draft`/`live`. Because a **draft Point that is only ever a TARGET is
> EP-inert** (wiring promotes only the SOURCE, #131) while `converged=True` is
> still reported, a `goal`-kind **Point** created without an explicit status is
> **born live** (issue #7856) — a goal that can never influence a verdict must
> not be creatable by default. The canonical representation of a goal remains
> an **Object**; the born-live rule is the legacy-Point-leg safety net.

### Layer-2 operating-model relations and `produces` restoration

Four owner-ruled decisions from 2026-12-09 (#15642, implemented in `pack_registry.py` / `relation_write.py`):

1. **`realises`, `serves`, `access` join the closed Layer-2 vocabulary** (13 → 16). Measured
   symptom behind it: a real business document produced **4 operators for 33 points (~12 %
   connectivity)** (the run is committed at `docs/evidence/14936/runs/om-probe/narrative.json`; a
   second probe of the same arm, `runs/narrative.json`, produced 7 for 31 — both minority
   connectivity) — the set could say what was decided and why, and nothing about who does what for
   whom. `dependsOn` absorbed both provision ("I do this for you") and use ("I read your data"),
   which can distinguish neither.
2. **`dependsOn` is narrowed to PREREQUISITE.** *"The target must exist, or must have happened, for
   this to work."* Without the narrowing it becomes the next `architecture`: the label the model
   reaches for because it is vague rather than because it is right.
3. **Direction is pinned, and the inverse spelling is forbidden.** `serves` records **provider →
   consumer**; the consumer's dependency is implied. `dependsOn` must not be used as `serves`'s
   inverse spelling — one fact, one edge.
4. **`outcome` is a core Object kind** (§5): the REALISED end state — what actually changed and why —
   distinct from `goal` (intended end), `indicator` (the measure) and a reading of an indicator (one
   measurement).

**Not adopted, for the record (#14936, `docs/evidence/14936/`):** `constraint` (ArchiMate — the
standard that invented it — deleted it in 2026, folding it into `requirement`, and our ontology
already splits it correctly: the limit is a `requirement` Object, the instrument behind it a
`standard`/`agreement` Object), `principle` (stays under `rule`), `stakeholder` (a `:Subject` plus
concern statements, linked by `addresses`), `driver`, `value`, `meaning`, `assessment`.

**`produces` restoration (#11083, owner ruling 2026-11-05, citing `#7848`'s `OVERRIDES:`):**
Restored as a Layer-2 meaning (`<-`, production entity → entity); the pre-#11083 mapping onto
`causes` changed the meaning and inverted the direction. `funds` remains a Layer-3 predicate (#2766
/ #7848 correction of 2026-11-08 withdrew its earlier promotion to Layer-2 semantics).

### Recency — the v3.2 deferred-granularity decision log

> **Decision log (v3.2, #398 open question):** temporal decay granularity = **deferred**
> (per-field / per-sourceType decay curves NOT shipped). Retained: the validated
> `0.95^years` modulation, T0-exempt, keyed on `sourceDate` else `ingestedAt`, recomputed
> per EP run via provenance-marked inherited baselines (`baseline_source='inherited-from-source'`,
> per-point time gate). Differentiated per-tier aging (§10 "ages differently") is a
> §10-implied follow-up; the extension point is the source-type registry's per-kind
> default/tier slot.

### Cascading invalidation — the #2488 rebuild-fold merge-blocker

**#2488 merge-blocker:** the rebuild-side fold decay applies to the *supersede*
fold only. The `PointInvalidated` rebuild fold (`_fold_point_invalidated`) ships
with **#2488**, so until it lands an invalidate→rebuild cycle **resurrects the
frozen posterior** (no fold re-applies decay). **#2490** is gated on #2488 and
adds `decay_clause('n')` to `_fold_point_invalidated`'s SET when it lands.
