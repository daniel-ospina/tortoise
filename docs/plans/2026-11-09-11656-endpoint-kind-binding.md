---
title: "#11656 scope — endpoint-kind binding for declared pack relations"
type: engineering
domain: platform
doc_status: live
created: 2026-11-09
subjects.team: epistemic-team
aboutSubjects: epistemic-team
aboutObjects: expansion packs, ontology enforcement, write path, AX
issue: daniel-ospina/tortoise#11656
epic: daniel-ospina/tortoise#7949
depends_on: daniel-ospina/tortoise#11000
stage: task-scope
---

# #11656 — scope

**Input:** `docs/research/2026-11-09-11656-kindpair-enforcement.md` (Parts I + II).
**Rulings:** owner, 2026-11-09 — D1, D2, D3, D5 recorded on #11656 (comment 6753057867).
**Revision 2** — rewritten after a fresh review found 1 P0 + 5 P1 at the revision-1 head (PR #11671
comment 6754329984). Every number below was re-measured un-truncated; the three claims that were wrong are
named in §10 so the correction is auditable.

---

## 1. Confirmed problem

A pack declares `relations[]: {predicate, mechanism, fromKind, toKind}`. **Nothing checks that a written
edge's endpoints have those kinds.** At the `#15195` re-derivation there were 43 declared relations across 7 packs, 40 carrying `fromKind`+`toKind` (a historical snapshot — ⛔ re-derive the live population from `packs/*/manifest.yaml`; the graded live declared population is `docs/evidence/11083/pack-relation-census.json`, and the inventory SHAPE is pinned by `tests/test_11656_endpoint_kind_binding_scope.py`).

> ⚠️ **Re-measured at `3d63339d` after `main` was merged into this branch, again at `4584d090` after
> `#11001` declared KIN-2's three, again at the #7860 lane's head after `#7860` declared the goal-measurement
> spine's three, and again here after `#15150`.** The `main` merge brought three new
> kind-bearing declarations (`pm:blocks` → `pm:card→pm:card`, `pm:partOfSprint` → `pm:sprint→pm:card`,
> `pm:assignedTo` → `pm:card→Subject`, all `IMPL`) plus `pm:onBoard`, which declares one `from`/`to` and no kinds.
> `#11001` then declared the three goal connections KIN-2 approved on 2026-11-05 and no child had written
> (`core:goal --ownedBy--> Subject`, `dev:epic --addresses--> core:goal`, `dev:indicator --addresses--> core:goal`).
> `#7860` step 1 promoted `indicator` to a CORE Object kind and declared the goal-measurement spine
> (`core:goal --measuredBy--> core:indicator`, `core:goal --hasTarget--> core:target`,
> `core:indicator --hasTarget--> core:target`, all `IMPL` / `semantics: addresses`), and re-pointed the
> KIN-2 row at the pack's new subclass spelling `dev:doraMetric --addresses--> core:goal`.
> **`#15150` (S11's pack amendment, `feat(15147)`) then moved `jobToBeDone`, `useCase`, `userJourney` and
> `valueProposition` from `pointKinds` to `objectKinds` in `packs/product-strategy/manifest.yaml`** — they are
> states the business moves through, not beliefs carrying EP confidence — which empties that pack's
> `pointKinds` and moves ONE relation's axis: `product-strategy:addresses` (`useCase→feature`) goes from
> `Point→Object` to `Object↔Object`. No relation was added or retired; the partition simply lost the
> `Point→Object` cell.
> The figures below were first measured at `e809803e` (32 kind-bearing, 31 `IMPL` + 1 `NAND`,
> 30 direct-shape (26 Object→Object), 7 disabled by §5.2) and are restated at the `#15195` re-derivation
> (a historical snapshot — ⛔ no live population is restated in this document: re-derive from `packs/*/manifest.yaml`;
> the graded live declared population is `docs/evidence/11083/pack-relation-census.json`): **40 kind-bearing,
> 40 `IMPL` + 0 `NAND`, 33 Object↔Object (39 direct-shape), 14 disabled by §5.2**. The argument does not move — every
> kind-bearing declaration still rides the operator path, and `create_edge` is still the wrong seam — but the
> counts are what a lane implements against, so they are stated at the head
> they were measured on. ⛔ The figures are NO LONGER re-derived on every run: the remembered-figure rows
> that did that (`TestTheInventoryTheScopeCites::test_totals`, the §1.1 partition row and the
> `docs/00_index.md` ledger row) were DELETED, because re-cutting them on every pack declaration is the
> pin treadmill that reddened `main`. What *is* still held: the census artifact's per-row `from_kind`/`to_kind` cells AND its
> `population` block (equal to a live re-derivation via `--check`), plus the per-row `written` cells by the
> graph write probe. The AXIS bucketing and the partition counts it feeds are graded by nothing and must be
> re-measured by hand — see §10's fourth-move row. Code citations below are **symbol-keyed** (`path.py::symbol`) and manifest citations by YAML key
> path (`packs/*/manifest.yaml::key.path`), never by line
> number, per this repo's recorded rule (`docs/architecture/S2-DECISION-SEAM.md`: *"assertions by NAME —
> never by line number"*) — a line number rots on the next `main` merge, which is how **8 of the 45 distinct
> citation targets** (71 occurrences) landed in a different enclosing symbol after that merge, and why one of
> them sent a lane from `create_direct_edge` to `list_batches`.

### 1.1 Three doors, not one — and the direct door is the dominant one

⚠️ **Revision 1 said two doors and excluded `create_direct_edge`. That was wrong, and it was a hole in the
issue's own target.** Measured:

| door | how a declared **label** reaches it |
|---|---|
| `create_operator` | `create_operator(op_type, src, [dst], label=<predicate>)` — and `ingest`'s reified arm |
| `create_edge` / `create_about_edge` | the structural predicates only |
| **`create_direct_edge`** | **`link_entities` (`sdk.py::TortoiseSDK.link_entities`)**: `if upper in ("IMPL","NAND") and operator is not True:` → `create_direct_edge(upper, from, to, …, label=label, …)`. **`ingest` reaches it too** (`sdk.py::TortoiseSDK._ingest`, the "operator-less per §8" arm) |

`create_direct_edge` takes `label` and validates **nothing** about declarations or kinds — its guards are
`op_type ∈ {IMPL,NAND}`, endpoints differ, confidence range, direction, endpoint exists / not-operator /
not-terminal, and the claim-class override. `undeclared_relation` fires only in `create_operator`
(`sdk.py::TortoiseSDK._create_operator`).

**And the direct door is the *dominant* shape, not a corner.** `_point_mediated_route` (`sdk.py::TortoiseSDK._point_mediated_route`)
reifies only when a `:Point` is involved — *"`Object↔Object` keeps the direct shape … `Point↔Object` is
operator-mediated … `Subject`/`Event` endpoints are not Point-bearing and take the Object path"*
(`sdk.py::TortoiseSDK._point_mediated_route`, its docstring) — and at that `#15195` head the 40 kind-bearing declarations partitioned as **33 Object↔Object**, **6 more
direct-shape but not Object↔Object** (4 `Object→Subject`, 1 `Object→Event`, 1 `Event→Object`), and **1
Point-involved** (`agent-ops:groundedIn` via `pointKinds: rationale`; the pair that used to sit beside it,
`product-strategy:addresses` `useCase→feature` via `pointKinds: useCase`, is `Object↔Object` since `#15150`
promoted `useCase` to that pack's `objectKinds`) — so **39 of the 40** took the direct shape through
`link_entities` and through `ingest` alike, and **the other 1 was reified by `ingest` only**. ⛔ No live partition is restated here — re-derive it from `packs/*/manifest.yaml` (the `--check` gate cannot see the axis partition). ⛔ The Point gate
is `ingest`'s, not `create_direct_edge`'s: `_effective_route` is called only inside `ingest`/its helpers
(`sdk.py::TortoiseSDK._ingest` and its `_check_endpoints` / `_check_endpoint_race` helpers), and `create_direct_edge`'s own docstring says so — *"`ingest()` adds the
terminal-endpoint guard below PLUS the Point-mediated route gate (#8499)"* (`sdk.py::TortoiseSDK._create_direct_edge`, its docstring). So
`link_entities` writes that 1 as a direct edge today — one `Object→Point` — which is why pin 14's
`link_entities` arm must still cover a Point-bearing pair in **both** directions (a synthetic fixture
can; the shipped packs no longer exercise the `Point→Object` side). ⚠️ The earlier "32 of 35" figure was the
**non-`Subject`** count relabelled (35 − 3 `Subject`), which absorbed the four non-`Subject` non-Object rows.
So a declared IMPL label over a mismatched **direct-shape** pair is writable today with no gate. **⇒ `create_direct_edge` is IN scope, gating the `label` only**
(its epistemic semantics are untouched).

### 1.2 Six call sites, and **two** of them are replay folds

1. `sdk.create_operator` — and `ingest`'s reified arm inherits it.
2. `sdk.create_direct_edge` — and `link_entities` + `ingest`'s plain-operator arm inherit it.
3. `projection/edges.py::_EdgeHandlers.create_edge`
4. `projection/edges.py::_EdgeHandlers.create_about_edge`
5. `projection/edges.py::_EdgeHandlers._create_edges` (**the operator replay fold**, reached from
   `projection/entities.py::_EntityHandlers._upsert_point_edges`) — it MERGEs operator edges directly and never calls `create_edge`. A
   live-only gate **diverges on `rebuild_all`**: the `derived == replay(journal)` class. The code says the
   two write one shape (*"#7902 fold-parity"*).
6. `projection/__init__.py`, the **`DirectEdgeCreated` replay fold** (`rebuild_all` pass-2b, fold starts
   in `_rebuild_all_replay`; it reads `etype = ev.get("edge_type")` and MERGEs it, *"mirroring
   create_direct_edge byte-for-byte on the edge shape"*) — the second fold, for the **other** label door.
   ⛔ **Where the predicate lives in a record at this fold is PRODUCER-DEPENDENT, and getting it wrong
   makes the gate a no-op:**
   - **structural-edge lane** (`sdk._record_structural_edge`, `sdk.py::TortoiseSDK._record_structural_edge`) journals `edge_type=rel`
     (the journal call in that same method), so `edge_type` **is** the declared predicate — `ownedBy`/`hasPart`/`dependsOn`, which
     the fold's own code names (*"the structural-edge lane's `ownedBy`/`hasPart`/`dependsOn`/… (#9553
     class 4)"*, `projection/__init__.py::FalkorProjection._rebuild_all_replay`);
   - **`create_direct_edge`** does **not** put its label in the rel type: it writes
     `rel_type = op_type  # IMPL / NAND` (`sdk.py::TortoiseSDK._create_direct_edge`) and carries the declared predicate as an edge
     **property** — `attrs["label"] = label` (`sdk.py::TortoiseSDK._create_direct_edge`), restored by this fold through
     `DIRECT_EDGE_ATTR_KEYS` (`projection/edges.py::DIRECT_EDGE_ATTR_KEYS`, applied in the fold at `projection/__init__.py::FalkorProjection._rebuild_all_replay`).

   ⇒ the rule at this fold must read the predicate as **`ev["label"]` when present, else `ev["edge_type"]`**.
   A gate keyed on `edge_type` alone sees `IMPL`/`NAND` — a predicate no pack declares — returns `unbound`, and
   never enforces the dominant door. Gating item 2 live and this fold not gated reproduces the same divergence
   as item 5, on the door §1.1 says is dominant.

⚠️ **This list is an inventory, NOT a completeness claim — and that distinction is the point.** The scoping
lane's own handoff on #11656 (comment 6755653065) records the failure class: four rounds each asserted a writer
set ("two" → three → five → six) and each was wrong, because a hand-count over `MERGE (a)-[:{rel}]->(b)` sites
misses one. So completeness is **measured, not claimed**: pin 18 re-derives the set of parameterised-rel-type
Cypher writers from the tree on every CI run and reds when one of them does not route through the rule. A lane
implements pins 1–18; it does **not** treat this list as the specification.

### 1.3 A declaration cannot be keyed on the predicate name

⚠️ **Revision 1's evidence for this was wrong** (it read `semantics: hasPart` as `predicate: hasPart`). The
claim holds, on different evidence. ⚠️ **The table below is the `#15195` snapshot** (⛔ it moves with every pack declaration — re-derive from `packs/*/manifest.yaml`; the repeated-predicate shape pin is in `tests/test_11656_endpoint_kind_binding_scope.py`):

```text
addresses   declared 8×, 8 DISTINCT pairs   (4 of them inside product-strategy alone)
hasTarget   2×, 2 pairs                     (core:goal→core:target, core:indicator→core:target — #7860)
contains    2×, 2 pairs                     (marketing, product-strategy)
targets     2×, 2 pairs
assignedTo  2×, 2 pairs                     (pm, venture — both Object→Subject)
hasPart     1×                                   <- NOT a multiplicity case at #15195 (a later #15643 row added a second)
```

So one predicate legitimately carries eight different declared pairs. Enforcing a declaration on the predicate
**name** globally would refuse most of them — which is the modelling error RDFS names when it says multiple
`rdfs:domain` values **conjoin**, and the reason `schema:domainIncludes` exists.

The live-graph counts stand but must be read correctly: 17 `dependsOn` edges and 47 `hasPart` edges exist, and
the **single** `hasPart` declaration with kinds (`dev:theme → dev:epic`) matches **none** of the 47 — because
those 47 are the operator part/whole shape (`edge_type = "hasPart" if op_type not in ("IMPL","NAND")`), not
the declared relation.

## 2. The rulings this implements

| # | ruling |
|---|---|
| **D1** | **Refuse** where the pair is declared **and both endpoint kinds are known**. **Never refuse** on an unknown / `unclassified` kind. **Severity declared by the pack; the policy applied by the graph.** |
| **D2** | A declared parent kind **accepts its declared subclasses** — closure over the declared kind, both spelling forms admitted, `equivalentTo` included. |
| **D3** | **Resolved (2026-12-20, owner ruling Option A + Explicit Cross-Pack Enforcement — `#11656` comment `7893190772`):** Core ↔ Core rules live in `CORE_RELATIONS` (`pack_registry.py::CORE_RELATIONS`) and bind on every graph; same-pack and Pack ↔ Core rules bind whenever that pack is installed (`pack ∪ core`); cross-pack rules live in the dependent pack with an explicit, acyclic `depends_on` declaration and bind **only when both Expansion Packs are installed** (or under the unconfigured `None` catalog union). Implemented in `kind_pair_binding.py::relations_for_namespaces` and `kind_pair_binding.py::kind_pair_verdict`. |
| **D5** | The **prevention half lives in this issue**. |

### 2.1 D1's precedence, stated — the contradiction in revision 1

Revision 1 left `mismatch → refuse` (unconditional) beside "read the level through `resolve_enforcement`",
whose fallback is `warn`. **No shipped pack declares any per-relation level** — every
`extraction.enforcement.relations` is `{}` or absent, and three packs set `default: 'warn'`. So the two rules
mandated opposite outcomes for the same input. The precedence is:

```text
severity = enforcement.relations[predicate]        # an EXPLICIT pack declaration wins
        ?? BLOCK                                   # the kind-pair default — NOT the enforcement map's 'warn'
```

The enforcement map's `default: warn` was set for the **label-declaredness** question (#1934: an *undeclared*
label is a vocabulary gap, so warn). A **declared** pair contradicted by the write is a different question
with a different answer, so it gets its own default. Both are pinned (§6 pins 8, 9).

> **OVERRIDES:** #1934's warn-not-block default, which is what `resolve_enforcement` falls back to — a
> *declared* pair contradicted by the write blocks instead of warning, because #1934 answered the
> **undeclared-label** question (a vocabulary gap, where warn is right) and this default answers the
> declared-pair question; the later owner ruling D1 (`#11656`, 2026-11-09) rules refuse-where-declared.
> Recorded here **and on `#1934` itself** (comment 6759287749, relayed with a cross-reference on `#11656`
> comment 6759288785) so the departure reads as intentional at the point a lane implements it, and so the
> next reader holding #1934's closed ruling cannot mistake this default for an accident. ⚠️ The marker's
> home is the ISSUE: this block is the ledger copy, `#1934` is the artifact a lane reads (review P3-2,
> PR #11671).

## 3. Alternatives considered and rejected

| alternative | why rejected |
|---|---|
| Gate `create_edge` only (the issue's own prescription) | covers only the declarations that also bind the structural path — 3 of 40 (8 %) at the `#15195` re-derivation. |
| Exclude `create_direct_edge` (revision 1) | **false**: it takes a `label`, and it is the dominant shape — 39 of the 40 declarations were direct-shape at the `#15195` re-derivation (§1.1); re-derive the live partition from `packs/*/manifest.yaml`. |
| Predicate-name-global constraint | refuses most of `addresses`' eight pairs (and the 17/47 live edges). The modelling error RDFS names. |
| Refuse on unknown kind too | contradicts `EXTRACTOR-V4-ARCHITECTURE.md` §4.4 S2.3 (*"FAIL-OPEN, never raises … `unclassified` is honest"*) and the AX admission test. |
| Warn-only everywhere | the permanently-degraded signal (brief §9.2); graph holds `pt_656aa190…` *"partial enforcement reads as fixed"*. |
| New manifest key + new per-graph policy record | unnecessary — `extraction.enforcement.relations` + `resolve_enforcement` exist; only the kind-pair **default** is new (§2.1). |
| Reuse `_resolve_traversal_path` as the gate | it matches by **bare suffix, case-insensitive, first-match-wins** — ambiguous by construction, and it returns ONE relation. Fine for a query hint, wrong for enforcement. |

## 4. The rule (one function, six call sites — two of them folds)

```python
kind_pair_verdict(*, predicate, from_kind, to_kind, bound_ns) -> Verdict
```

| verdict | when | caller behaviour |
|---|---|---|
| `unbound` | no installed pack declares `predicate`, **or** the declaration does not bind (§5.2) | write; existing `undeclared_relation` warn path unchanged |
| `ok` | a declaration binds and both actual kinds resolve inside `expand_kind(declared)` | write |
| `unknown_kind` | an actual kind is missing or `unclassified` | **write**, reported as its **own** state, counted — never merged with a refusal |
| `mismatch` | a declaration binds and an actual kind falls outside the closure | **refuse** unless the pack declares a non-blocking level (§2.1), with the three AX parts: the predicate, the declared from/to kinds, the actual kinds, **and the declared predicates for the actual pair** |

⛔ **At a replay fold (§1.2 items 5 and 6) the `mismatch` arm does NOT raise, and does NOT skip.**
`rebuild_all` must never refuse a committed record — R1 and the brief's D4 — and it must not *omit* the write
either, because a skip is exactly the live≠replay divergence this work exists to prevent. The fold
**computes the same verdict, emits and counts it, and writes anyway**. Getting this wrong in either direction is
a shipped defect, so it is stated here rather than left to the implementation: "refuse" is a *live-write*
disposition, and the fold's disposition is "classify and report" (the same shape
`pack_state.graph_kind_namespaces` / #9068 uses for the same reason).

⚠️ **And the pins must be WRITE-aware, or they cannot see a skip.** A fold that computes `mismatch`, emits and
counts it, then `continue`s before its `MERGE` still "produces the same verdict as live" — so verdict equality
alone is green over exactly the defect this paragraph forbids. Pins 15 and 15b therefore assert **verdict
equality AND edge-presence equality** (the committed edge is still written); pin 18 cannot cover it either,
because a fold that classifies then skips still "routes through" the rule.

Endpoint kinds are normalised with **`StatusFoldIndex.kind_forms_for` ∪ `PackRegistry.expand_kind`** — neither is
a superset (measured: `kind_forms_for('dev:issue')` has `issue` but not `pm:issue`; `expand_kind` has
`pm:issue` but not `issue`), both sides case-folded because kinds are stored **verbatim**
(`domain_validators.py::validate_portfolio_shape`).

**Where each call site gets its kinds — no extra round trip at any of them:**

| site | source |
|---|---|
| `create_operator` | the existing per-label probe (`sdk.py::TortoiseSDK._create_operator`) — add the kind property to its `RETURN`, the same zero-extra-round-trip shape `#2351` uses for `claimClass` |
| `create_direct_edge` | its own existing probe (`sdk.py::TortoiseSDK._create_direct_edge`) returns **five** columns — `id, is_operator, status, outdated, claimClass` (unpacked as `_label, is_op, status, outdated`, with `claimClass` aggregated separately) — so add the kind property as a **sixth** |
| `create_edge` / `create_about_edge` | `_resolve_entity` already returns `properties` (consumed for the `aboutDocument` refusal at `projection/edges.py::_EdgeHandlers.create_edge`) |
| `_create_edges` (operator fold) | it already resolves the descriptor's endpoints |
| **`DirectEdgeCreated` fold** | its per-label endpoint probe (`projection/__init__.py::FalkorProjection._rebuild_all_replay`, the pass-2b `DirectEdgeCreated` fold) returns **only `p.id`** — the label sweep supplies the node LABEL (`Point`/`Object`/`Subject`/`Event`), not the kind property. It must add the kind property to that `RETURN`, the same shape as the two rows above; without it the rule is called with no kind and the fold's gate reports `unknown_kind` for every record |

**`create_operator`'s synthetic node carries no kind** — the pair is `(source_id, each target_id)` from the
**arguments**; never read it off the stored typed edges.

## 5. Implementation

### 5.1 The installed-pack filter (net-new, small)

`list_relations()` is whole-catalog and already reached on every labelled `create_operator` — through
`pack_registry.declared_relation_predicates()` (#2766), which `create_operator` calls at
`sdk.py::TortoiseSDK._create_operator` when it builds the declared set —
so the rows are free; the missing piece is `relations_for_namespaces(names) -> rows`, honouring
`ResolvedPackSet`'s **tri-state** (`None` ⇒ catalog union; `frozenset()` ⇒ deliberately empty; a set ⇒
recorded ∪ data). Reuse `pack_state.resolved_pack_set_for_graph` — it exists for bare-graph seams.

### 5.2 The binding test (D3) — cross-universe declarations, not 2

⚠️ **Revision 1's rule ("both kinds resolve into the *declaring pack's* universe") would have silently
disabled many declarations** — never enforced, never warned about. The list below is the `#15195` snapshot (⛔ the live list moves with every pack declaration — re-derive it from `packs/*/manifest.yaml`; the shape pin is `test_the_declarations_a_naive_binding_test_would_disable` in `tests/test_11656_endpoint_kind_binding_scope.py`). They are:

```text
dev:implements               dev:issue              -> product-strategy:feature
dev:deploysTo                dev:code               -> core:deployment
portfolio:constrainedBy      venture:investment     -> portfolio:mandate
portfolio:marks              portfolio:valuationMark-> venture:investment
product-strategy:manifests   dev:incident           -> product-strategy:customerProblem
dev:epic                     dev:epic               -> core:goal          (a FOREIGN namespace, `#11001`)
dev:doraMetric               dev:doraMetric         -> core:goal          (a FOREIGN namespace, `#11001`)
core:goal                    core:goal              -> core:indicator     (a FOREIGN namespace, `#7860`)  # `measuredBy`
core:goal                    core:goal              -> core:target        (a FOREIGN namespace, `#7860`)  # `hasTarget`
core:indicator               core:indicator         -> core:target        (a FOREIGN namespace, `#7860`)  # `hasTarget`
pm:assignedTo                pm:card                -> Subject          (a LAYER, §5.3)
venture:assignedTo           venture:actionItem     -> Subject          (a LAYER, §5.3)
venture:holds                venture:investment     -> Subject          (a LAYER, §5.3)
core:goal                    core:goal              -> Subject          (a LAYER, §5.3)  # `ownedBy`, `#11001`
```

**Rule:** a declaration binds when each endpoint kind resolves into **the namespaces the declaration itself
names** — the declaring pack ∪ any namespace it names explicitly (`core:` counts) — not the declaring pack
alone. `portfolio:marks` is the load-bearing case: `domain_validators._portfolio_mark_contract`
(`domain_validators.py::_portfolio_mark_contract`) reads it.

### 5.3 Layer-valued declarations (the `#11000` dependency has LANDED)

`Subject` is a **layer** (`CORE_ENTITY_TYPES`), not a kind; the manifest validator already accepts it as a
core kind (`pack_registry.py::PackRegistry._validate`), and its `core_parents = CANONICAL_OBJECT_KINDS | CORE_ENTITY_TYPES` line already treats entity types as hierarchy parents — so the
reading is *"a Subject or any subtype"* (W3C SHACL UCR, verbatim).

✅ **`#11000`'s §6 leg has landed** (`main` `a7da06cc`, *"`subclassOf` widens to its parent, and the CORE
hierarchy (§6) reaches the expansion table"*): `expand_kind('Subject')` now returns **12** kinds — the six
bare (`Subject`, `legalPerson`, `naturalPerson`, `organization`, `role`, `team`) plus their six `core:`
spellings. A layer-valued declaration therefore **binds**: `toKind: Subject` admits any `Subject` subtype,
so the four such rows (§5.2: `assignedTo` twice, `holds`, `ownedBy`) resolve on the kind axis instead of being held
`unbound`. The `unbound` verdict for the layer case, and the false-refusal risk that hung off it (R5), are
gone; **pin 12 now asserts the landed behaviour**, so a regression of the §6 leg reds instead of silently
turning every layer-valued declaration `unbound` again.

### 5.4 Severity — reuse, and fix the seam's scope

Read `enforcement.relations[predicate]` through the existing seam (§2.1). ⚠️ **Fix in the same change:**
`resolve_enforcement` (`enforcement.py::resolve_enforcement`) iterates `reg.packs.values()` — the **whole catalog** — and takes
the **max** severity, so one pack's `block` would block another pack's unrelated edge on the same predicate.
Resolve over the **installed** set. Both arms are affected, differently: the max-severity arm
(`enforcement.py::resolve_enforcement`, the bare-kind max-severity arm) scans `reg.packs.values()` for a **bare** kind or relation and has **no
production caller today**; the two live `kind=` callers (`projection/entities.py::_emit_fold_violation`,
`kind_classifier.py::KindClassifier.classify_items`) pass **namespaced** kinds and so resolve exclusively through
`reg.get_pack(ns)` (`enforcement.py::resolve_enforcement`, the namespaced arm) — still against the **whole catalog**, so a pack this graph
does not install still decides the level. The label leg never reaches this seam at all:
`create_operator` does its own inline membership check (`enforcement.py`, its module docstring).

### 5.5 The prevention half (D5) — extend the resolver that already exists

⚠️ **Revision 1 said `fromKind`/`toKind` are "acted on in exactly one place". That is false** — there are
**four** production readers, and two of them are D5's own job:

- `domain_validators.py::_portfolio_mark_contract` — one pack's portfolio shape.
- `sdk._resolve_traversal_path` (`sdk.py::TortoiseSDK._resolve_traversal_path`; the live call is in `sdk.py::TortoiseSDK._tortoise_fts_query`) — **kind pair → `{predicate, fromKind, toKind}`**,
  i.e. exactly `allowed_relations(from_kind, to_kind)`. ⛔ **Not reusable as the gate** (bare-suffix,
  first-match-wins, returns one relation) — but it must be **named**, or a lane will implement D5 twice.
- `value_extractor._relation_endpoint_refs` (`value_extractor.py::_relation_endpoint_refs`) — the kind→kind adjacency, called twice inside
  `compile_value_brief` (twice, `value_extractor.py::compile_value_brief`); its output rides `pack_refs` and is consumed by
  `extractor_v2._select_pack_kinds` (`extractor_v2.py::_select_pack_kinds`) to choose **which kinds to offer together**. **Wired**,
  for a narrower job than this issue needs.
- ⛔ **`pack_hierarchy._matching_row` (`pack_hierarchy.py::_matching_row`) + `_binding` (`pack_hierarchy.py::_binding`) — the pair→WRITER resolver, and it
already exists.** `_matching_row` joins a hierarchy entry to its `relations[]` row on the declared
  `(fromKind, toKind)` (plus `predicate`/`semantics` — `decomposesInto` with `semantics: hasPart` is one
  declaration written twice), and `_binding` turns the match into a write-path verdict. It is
  **production-reachable on the live path**: `relation_write.apply_relation_edges`
  (`relation_write.py::apply_relation_edges`, imported and called inside `sdk.py::TortoiseSDK._extract_session_v2`)
  → `plan_relation_edges` → `declared_hierarchy(registry)` → `_resolve`
  (`pack_hierarchy.py::_resolve`) → `_binding` + `_matching_row` (both in `pack_hierarchy.py`). ⛔ The **join** is in
  `_resolve`, **not** in `plan_hierarchy_edges` (`pack_hierarchy.py::plan_hierarchy_edges`), which matches on the
  already-resolved `edge.from_kind`/`edge.to_kind`; and the symbol is **not** `sdk.apply_relation_edges`
  — `TortoiseSDK` has no such method. **Reuse its join — this is the "do not add a fourth resolver" rule
  applied to itself, and the pin over this chain lives in `tests/test_11656_endpoint_kind_binding_scope.py`.**

**The delta:** use that same map to choose **which relation labels to offer for a pair**, derived from
`ontology.relations[]` (⛔ no live population is restated here — re-derive the declared/kind-bearing/distinct-pair counts from `packs/*/manifest.yaml`; the graded live declared population is `docs/evidence/11083/pack-relation-census.json`; at the `#15195` re-derivation there were 43 declared relations, **40 of them kind-bearing** — there were THREE `declarationOnly`
rows at that head (`pm:onBoard`, and `product-strategy:competesWith` / `product-strategy:options`, which
`#15195`'s charged-set decision left binding no mechanism and no kind pair — their endpoints are the
unconstrained layer `Object` on both sides, so none maps a KIND pair — collapsing to **39** distinct `(fromKind, toKind)` pairs:
`venture:asset→venture:program` was declared twice, by `protects` and `producedBy`) — **not** `extraction.relationTemplates[]` (declared but
unshipped; only `packs/_template` has it, commented out). Reuse `extractor_v2.build_master_list`, which
already carries the per-graph tenant-narrowed kind vocabulary.

**Guidance, not a closed list.** #7852's owner ruling makes the Layer-3 `label` **free**; hard-forbidding an
off-list label would contradict it. Off-list stays legal → the *undeclared* case → **warn** (as now).
Over-constraining at decode **costs recall** (brief §10.4), so it is per-pair and permissive where the pair is
undeclared.

## 6. Verification — CI pins (offline, deterministic, sub-second per #11454)

| # | pin | the failure it prevents |
|---|---|---|
| 1 | declared pair contradicted → `mismatch`, message names predicate + declared kinds + actual kinds + the permitted alternatives | a refusal the caller cannot act on (AX rule 2) |
| 2 | declared pair matched → `ok` | false refusal |
| 3 | **`unclassified` / missing kind → `unknown_kind`, never `mismatch`** | contradicting S2.3's fail-open decision |
| 4 | declared parent + declared **subclass** → `ok` (D2) | refusing truthful edges |
| 5 | bare `dev:issue` **and** `issue` spellings both → `ok` | the verbatim-spelling trap |
| 6 | `equivalentTo` sibling (`dev:issue` ↔ `pm:issue`) → `ok` | refusing truthful edges |
| 7 | a pack **not installed** on the graph cannot authorise its relations | a graph-wide catalog leak (D3) |
| 8 | **no** `enforcement.relations` entry → `mismatch` **BLOCKS** (the kind-pair default) | the D1 ruling being unreachable (the §2.1 defect) |
| 9 | an explicit `{predicate: warn}` → warns and writes; `{predicate: block}` → refuses | the override being unreachable |
| 10 | **each of the 14 cross-universe declarations binds** — `portfolio:marks`, `dev:implements`, … (§5.2) | 35 % of declarations silently disabled |
| 11 | `addresses` between two non-declared kind pairs → `unbound`, **not** `mismatch` | the predicate-name-global error (eight pairs) |
| 12 | a layer-valued declaration (`toKind: Subject`) **binds** — `expand_kind('Subject')` carries the §6 subtypes (§5.3) | a regression of the §6 leg silently turning every layer-valued declaration `unbound` again |
| 13 | **mutation**: deleting the binding test reds ≥1 pin | the guard asserted by prose |
| 14 | **`create_direct_edge`** refuses a declared mismatched label — **both** the `link_entities` arm (including a **Point-bearing** pair: that route has no Point gate, §1.1) and the `ingest` arm | the P0 — an ungated third door |
| 15 | the **operator** replay fold (`_create_edges`) produces the same verdict as live **and still writes the committed edge** (verdict equality alone is satisfied by a fold that classifies then `continue`s before its `MERGE`) | `rebuild_all` divergence |
| 15b | the **`DirectEdgeCreated`** replay fold (`projection/__init__.py` pass-2b) produces the same verdict as live **and still writes the committed edge**, and it reads the predicate from `ev["label"]` when present, else `ev["edge_type"]` (§1.2 item 6) | the same divergence on the second fold; a verdict-only pin is green over a skip; and a gate keyed on `edge_type` alone sees only `IMPL`/`NAND` for `create_direct_edge` records and silently never enforces the dominant door |
| 16 | `resolve_enforcement` resolves over **installed** packs, not the catalog max | one pack blocking another's predicate |
| 17 | the prevention guidance lists the declared pairs for an endpoint pair and omits none | a silent gap between gate and guidance |
| 18 | **writer census** — a mechanical re-derivation of every parameterised-rel-type Cypher write site under `tortoise/` (regex over `MERGE`/`CREATE (…)-[:{rel}]->`, filtered to a non-literal rel type), asserting each routes through `kind_pair_verdict` or is named in a declared exemption list | **a new writer silently bypassing the gate** — the completeness claim that failed four review rounds on #11656 (§1.2). A hand-counted list cannot prevent this; a census can |

⚠️ **This table is the pin set #11656's GATE lands with — it is not the count of the file that ships in THIS PR.**
This PR lands `tests/test_11656_endpoint_kind_binding_scope.py`, which holds **26 test functions / 28 collected**
(two are parametrised over the two docs — `test_every_cited_markdown_path_resolves` and
`test_neither_doc_cites_a_line_keyed_reference`, one case per doc; that is the whole 26→28 delta). The two
populations are deliberately different: the file pins the
**scoping facts this document rests on** — the inventory (§1), the three doors (§1.1), the two replay folds
(§1.2 item 6), the four readers (§5.5), and the two docs' registration/resolution — while the 19 rows above
(`1…15`, `15b`, `16–18`) are the pins the *implementation* must satisfy. The difference between those 19
gate rows and this file's own population is the reader-and-doc pins the review cycles added. A body or
summary that reported "18 pins" was reporting this
table's row count against that file, and was stale on both.

**Do not** assert on `create_edge` only — at the `#15195` re-derivation it covered 3 of 40 and left the rest untested; re-derive the live population from `packs/*/manifest.yaml`. **Do not** gate one
replay fold: there are **two** (pins 15, 15b), and each covers a different door. **No** extractor call counts
as evidence for the prevention half: `extractor_v2.py` has **0** `create_edge` / **0** `create_operator` calls
today, so pin 17 is a **unit/contract** test. Pin 18 is what makes pins 1–17's *population* trustworthy: it
asserts the writer set rather than restating it.

**Tier E (#11454, never a merge gate):** on a real corpus, a declared relation reaches the graph only between
the declared kinds; a read-side census reports the pre-existing population.

## 7. Wiring

| touch point | type | covered by |
|---|---|---|
| `sdk.create_operator` / `sdk.create_direct_edge` | write path | §4 |
| `projection/edges.py` `create_edge` / `create_about_edge` / `_create_edges` | write path | §4 (pin 15) |
| `projection/__init__.py` `DirectEdgeCreated` fold (pass-2b, `_rebuild_all_replay`) | write path | §4 (pin 15b) — the second replay fold |
| `pack_state.resolved_pack_set_for_graph` | DB read | reused — its `graph_kind_namespaces` leg is **O(nodes)**; **must not** run per write (derive from the `:PackInstall` leg, or cache keyed on the data leg) |
| `enforcement.resolve_enforcement` | decision seam | fixed in §5.4 |
| `pack_registry.expand_kind` / `StatusFoldIndex.kind_forms_for` (via `reg.status_fold_index`) | vocabulary | reused, union |
| `extractor_v2.build_master_list` / `value_extractor._relation_endpoint_refs` | prompt guidance | §5.5 |
| `docs/EXPANSION_PACKS.md` §"Declaring a relation" | docs | state that a declaration now **binds**, and what `unbound`/`unknown_kind` mean |
| `docs/00_index.md` §5 | docs ledger | add this scope + the research brief |
| **#11000 §6 core hierarchy** | dependency | **LANDED** (`main` `a7da06cc`) — the layer case (§5.3) binds; pin 12 guards the leg |

## 8. Risks

| # | risk | handling |
|---|---|---|
| R1 | a refusal on a **legitimate** legacy write | the rule is a write gate, never retro-applied; `rebuild_all` must not refuse a committed record |
| R2 | the O(nodes) installed-pack read per write | §7 — never per write |
| R3 | live/replay divergence | pins 15 **and 15b** — one per replay fold |
| R4 | the gate reads "done" while nothing emits business relations | pin 17 is a unit/contract test |
| R5 | a regression of the landed `#11000` §6 leg re-`unbound`ing every layer-valued declaration | §5.3 — pin 12 asserts the layer case **binds** |
| R6 | blocking by default surprises an existing caller | it is the ruling; `enforcement.relations[predicate] = warn` is the declared escape, and pin 9 proves it |

## 9. Out of scope

- Retro-active repair of existing edges (R1).
- Any change to `docs/ONTOLOGY.md` (owner-gated by its own `CRITICAL RULE`).
- Choosing between the epic's route (A) operator-emission and (B) structural-emission for business relations
  — the epic plan §5.3a (**carried by `#11685`**) reserves that for the owner; this scope is
  route-independent.
- `#11484`'s I10 (`predicate -> {admitted_by, verb, record_carried}`) supplies the predicate→verb/namespace
  map **only**; it carries **no** `fromKind`/`toKind` field, so the pair map is derived **inside this issue**
  from `list_relations()`. Not a blocking dependency.

## 10. Errata — corrections made to earlier revisions of this document (auditable)

| earlier claim | the truth | how it was found |
|---|---|---|
| "two writers: `create_operator` + `create_edge`" | **three** — `create_direct_edge` takes a `label` and validates nothing | fresh review (P0) |
| "`hasPart` declared by 4 packs with 4 different pairs" | `hasPart` as a predicate is declared **once**; the **five** rows that produced the miscount carried `semantics: hasPart` over **four** different predicates (`decomposesInto`, `contains` ×2, `partOf`, `partOfSprint`). Real evidence at that head: `addresses` ×6, `contains` ×2, `targets` ×2 (now ×8) | fresh review (P1), confirmed by recount |
| **the DECLARED POPULATION moved under this scope's figures** (36 → 39 relations, 35 → 38 kind-bearing, 34 → 37 `IMPL`, 28 → 30 (`Object↔Object`), 3 → 4 `Object→Subject`, 33 → 36 direct-shape, 8 → 11 naive-D3 casualties, `addresses` 6× → 8×) | `#11001` declared KIN-2's three approved goal connections and left EVERY figure in this doc and in `docs/00_index.md` stale; nothing re-measured them | `TestTheInventoryTheScopeCites` caught it (8 reds plus the ledger row), which is the pin doing what its own docstring promises: *"a manifest edit that makes a scope claim false reds here instead of rotting in prose"* |
| **the DECLARED POPULATION moved AGAIN** (39 → 42 relations, 38 → 41 kind-bearing, 37 → 40 `IMPL`, 30 → 33 (`Object↔Object`), 36 → 39 direct-shape, 11 → 14 naive-D3 casualties) | `#7860` step 1 promoted `indicator` to a core Object kind and declared the goal-measurement spine (`measuredBy`, `hasTarget` ×2) — the same class of drift as the row above, on a pack edit that is not about this scope at all | `TestTheInventoryTheScopeCites` again (3 reds: totals, the repeated-predicate table, and the naive-D3 list), which is why those figures are DERIVED from `packs/*/manifest.yaml` rather than quoted |
| **the AXIS of one relation moved, not the population** (33 → 34 `Object↔Object`, 39 → 40 direct-shape, 2 → 1 Point-involved; totals unchanged at 42 / 41 / 40 `IMPL` + 1 `NAND`) | `#15150` (`feat(15147)`, S11's pack amendment) moved `jobToBeDone`, `useCase`, `userJourney` and `valueProposition` from `pointKinds` to `objectKinds` in `packs/product-strategy/manifest.yaml` — so `product-strategy:addresses` (`useCase→feature`) left the `Point→Object` cell for `Object↔Object`. Same drift class as the two rows above: a pack edit that is not about this scope, and a doc sweep that did not reach it | **2 reds, in TWO classes** — `TestTheInventoryTheScopeCites::test_the_direct_shape_partition_34_object_and_40_non_point` (the partition dict — `main` spelled this node `…_33_object_and_39_non_point` at the head that redded; this change's own sweep re-derived it to `34/40`, and that is the id at this head) and `TestTheDocsAreDiscoverableAndResolve::test_the_inventory_in_the_LEDGER_matches_the_pinned_copies`, which reds on the SCOPE's direct-shape claim (`the scope's direct-shape claims are ['39'], the packs derive 40`) before it ever reaches the ledger row it is named for. ⚠️ An earlier revision of THIS row credited both reds to `TestTheInventoryTheScopeCites`; that class does not hold the second one — measured by restoring `origin/main`'s copy of this file AND of the pin module, then reading the two failing node ids. ⚠️ **Neither red was observed on `main`** — its `python-ci` runs were all `cancelled` before that shard ran, so the union-rates table the `ci-introduced-failure` predicate reads held no row for them, and the red first surfaced on PR #15209's shard. ⛔ BOTH nodes named in this row have since been DELETED (they pinned remembered figures). ⚠️ What still grades those cells is only PARTIAL: `--check` holds the per-row `from_kind`/`to_kind` cells and the `population` block, and the per-row `written` cells are graded by the graph write probe (`tests/test_pack_logic_writeprobe_11083.py` — ⛔ NOT by `--check`, whose `_diff_hermetic` deliberately EXCLUDES `written`/`written_direction`); but the AXIS bucketing and the partition counts it feeds are graded by NOTHING after the deletion (measured: moving `useCase` `objectKinds`→`pointKinds` on a packs copy leaves `--check` GREEN while the partition moves 33→32 / 39→38) — re-measure them by hand |
| **the CHARGED-SET decision retired one kind-bearing row and its mechanism** (42 → **43** declared relations, 41 → **40** kind-bearing, 40 `IMPL` + 1 `NAND` → **40 `IMPL` + 0 `NAND`**, 34 → **33** `Object↔Object`, 40 → **39** direct-shape; `declarationOnly` 1 → **3**; §5.2-disabled stays **14** — ⛔ NOT a delta of this move: §5.2's own list has carried 14 entries since `#7860`, `competesWith` was same-pack (`product-strategy:feature → product-strategy:competitor`) so it was never in the cross-universe set, and §1's/§5.2's `11` was ALREADY stale before `#15195`) | `#15195`'s owner-decided charged-set change (2026-12-03, *"Competition is a CHARGED SET, not a pair"*), landed by `#15496`: `competesWith` became a declaration-only charged set — it keeps no KIND endpoints (its `from`/`to` are the unconstrained layer `Object`), so it left the kind-bearing population and no `NAND` mechanism remains — and the new `options` declaration arrived with the same unconstrained layer `Object` on both sides, so it maps no KIND pair either. A RECLASSIFICATION, not a lost capability: the charge moved to the charged-set writer. Same drift class as the rows above — a pack edit that is not about this scope | **the ledger row and NO test** — this is the drift that rotted `main` behind `#15195`: nothing re-measured this document, `docs/00_index.md` or `docs/evidence/11083/pack-relation-census.json`, and the pins that had remembered the old figures (`test_totals`, the §1.1 partition row, the `docs/00_index.md` ledger row, the doc test-count row) were reddening PRs that touched none of these packs. Those pins are DELETED in the same change that refreshed the census artifact with its own instrument, so the figures in this document are re-derived from `packs/*/manifest.yaml` rather than quoted. What IS still held: the artifact's PER-ROW cells and its `population` block by `--check` (a live re-derivation), and the per-row `written` cells by the write probe. What is graded by NOTHING is the AXIS partition, the test-count figures and §1's PROSE aggregates — those were re-measured by hand. Measured on pristine `main` at `63533f2ab1c3`, while the repo queue (`PR-BACKLOGGED`) meant `python-ci` had no verdict |
| "`fromKind`/`toKind` acted on in exactly one place" | **four** readers, incl. `_resolve_traversal_path` which is D5's own job, and **`pack_hierarchy._matching_row`/`_binding` — a pair→writer resolver that already exists and must be reused, not rebuilt** | fresh review (P1) |
| "`_relation_endpoint_refs` has no production consumer" | it is **wired**, for kind co-selection | `[VGATE]` round 1 |
| "30 of 32 declare a mechanism" | **35 of 35** (34 IMPL + 1 NAND), incl. `hasPart`/`dependsOn` — figures at that head; **38 of 38** (37 IMPL + 1 NAND) after `#11001` | `[VGATE]` round 1 |
| "`mismatch` → refuse, unconditionally" beside "read the level through `resolve_enforcement`" | contradictory — the map's default is `warn` and no pack declares a level. Fixed by §2.1 | fresh review (P1) |
| "both kinds in the declaring pack's vocabulary" | disables **8** of 35 cross-universe declarations. Fixed by §5.2 | fresh review (P1) |
| "leaves 31 untested" | `create_edge` covers 2 ⇒ leaves **33** | fresh review (P2) |
| "five call sites" / "four writers" (revision 3) | **six**, and **two** of them are replay folds — the operator fold *and* the `DirectEdgeCreated` fold (`projection/__init__.py` pass-2b), which carries declared predicates from **two** producers: rel type for the structural-edge lane, a `label` property for `create_direct_edge`. Fixed by §1.2 item 6, §4, pins 15/15b | fresh review (P1) — found by opening the second fold's own `#9553 class 4` note |
| **earlier defect:** "32 of the 35 are Object→Object" (§1.1) | it was the **non-`Subject`** count relabelled (35 − 3 `Subject`), which absorbed the four non-`Subject` non-Object rows — two of them Point-involved. The corrected figures (since moved again by `#11001`, by `#7860`, by `#15150` and by `#15195` — see the re-measurement note in §1) are pinned by NO RUNNING ASSERTION (⛔ the `test_the_direct_shape_partition_34_object_and_40_non_point` node named in earlier revisions was DELETED when the remembered-figure family was retired). `--check` holds the per-row kinds, but NOT the axis partition these figures come from, so re-measure them by hand | fresh review, and a lane building pin 14's fixture from `addresses` would have watched the `useCase→feature` row reify and concluded the direct door is not the dominant shape |
| **earlier defect:** the list of call sites presented as the specification | an **inventory**, not a completeness claim: four review rounds each asserted a writer set and each was wrong. Completeness is now **measured** (pin 18) | the scoping lane's handoff on #11656, confirmed by a fresh review |
| §2.1's **"Recorded here"** for the `#1934` departure (revision 4) | the marker's **home is the ISSUE**, not this ledger: it is now on `#1934` itself (comment 6759287749 — the `OVERRIDES:` line naming #1934's warn-not-block), relayed with a cross-reference on `#11656` (comment 6759288785); this doc keeps the ledger copy | fresh review (P3-2) — `#1934` was CLOSED and held **0** `OVERRIDES` comments, so the departure read as an accident at the only artifact a lane reads |
| "reached from `sdk.apply_relation_edges` (`sdk.py::TortoiseSDK._extract_session_v2`)" (revision 3) | **that symbol does not exist** — `TortoiseSDK` has no such method. It is `tortoise.relation_write.apply_relation_edges` (`relation_write.py::apply_relation_edges`), imported and called inside `sdk.py::TortoiseSDK._extract_session_v2`. And the pair→writer **join** is not in `plan_hierarchy_edges` (`pack_hierarchy.py::plan_hierarchy_edges`, which matches the already-resolved `edge.from_kind`/`edge.to_kind`): it is in `declared_hierarchy` (`pack_hierarchy.py::declared_hierarchy`) → `_resolve` (`pack_hierarchy.py::_resolve`) → `_binding` (`pack_hierarchy.py::_binding`) + `_matching_row` (`pack_hierarchy.py::_matching_row`). Fixed by §5.5, and pinned by `test_the_fourth_reader_is_the_pair_to_writer_resolver` inside `_resolve`'s own source | fresh review (P2) — found by opening `sdk.py::TortoiseSDK._extract_session_v2`, which is an *import* |
| **earlier defect:** the `path.py::symbol` locators that replaced the line numbers | **three of them named a symbol that does not exist** — `_upsert_point_edges` is a method of `_EntityHandlers`, not `_EdgeHandlers`; `plan_hierarchy_edges` is defined in `pack_hierarchy.py` and imported *inside* `plan_relation_edges`, so `relation_write.plan_hierarchy_edges` is not a module attribute; and `_rebuild_all_replay` is a method of `FalkorProjection`, not a module-level name. Each now cites the class that holds the method, and `test_every_python_symbol_citation_resolves` imports the module and resolves every citation **in these two documents** — so the class cannot return there. ⚠️ What it does NOT cover, stated rather than implied: this file's own three historical quotations (the broken forms above, kept as the record) and any citation whose file does not exist under `tortoise/`, `tests/` or `tools/` — the first is a declared exception, the second now reds | fresh review (P2) for the first two; the third (`_rebuild_all_replay`) was found by the first run of the new resolution pin — the reviewer opened that citation and did not flag it |
| §1.3's multiplicity table listed `addresses` / `contains` / `targets` / `hasPart` and omitted `assignedTo` ×2 | `assignedTo` is a **fourth** multiplicity case (`pm:assignedTo` and `venture:assignedTo`, both Object→Subject), which the pin already asserted — so the table contradicted a row beside it. The table now lists it | fresh review (non-blocking note), reconciled against the pin |
| the handoff citation above the inventory (§1.2 item 6) named **comment 3020037081** on `#11656` | **that id resolves to nothing** — `gh api repos/daniel-ospina/tortoise/issues/comments/3020037081` → `404 Not Found`, and it is no review id either. The handoff is **comment 6755653065** (`"Not dispatch-ready — handoff record"`, whose own writer-set table reads *"two primitives"* → **three** → *"five call sites"* → **six**), which is the text the sentence paraphrases. Corrected to that id | fresh review (P3) — this document bans line-keyed citations because a pointer that rots silently cannot be followed, and this one was already unfollowable at the head, in the paragraph that justifies the "completeness measured, not claimed" rule |

## 11. Downward-closure example correction (the brief's §4.3)

Review P3-1 found the **brief's** transitivity example named `dev:requirement` as a kind reached downward
from `WorkItem`. It is not a kind — it is a read-only legacy spelling of `product-strategy:requirement`
(`pack_registry.LEGACY_KIND_ALIASES`) — and the declared row (`requirement: WorkItem`) is a **direct child**,
not a grandchild. Corrected in `docs/research/2026-11-09-11656-kindpair-enforcement.md` §4.3 to
`Object` → `Project` → `dev:epic`, and pinned so it cannot rot back
(`test_every_carries_example_resolves_to_a_declared_kind`,
`test_the_downward_example_is_a_pack_kind_two_levels_below_a_core_kind`). Nothing in §5, D2 or pins 4/12
moved: the closure is still transitive in both directions — only the example that demonstrated it was wrong.
