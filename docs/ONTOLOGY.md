---
title: "Tortoise — Canonical Ontology v3.40"
type: data
domain: data
status: live
created: 2026-08-05
updated: 2026-12-04
ownedBy: epistemic-team
aboutSubjects: epistemic-team
aboutObjects: tortoise
doc_status: live
---

# Tortoise — Canonical Ontology v3.40

> **Status:** LIVE — canonical. Co-located with the code it governs (tortoise repo).
> **Supersedes:** ONTOLOGY_v2.5.md (eldato repo, deprecated).
>
> **⭐ This document states the model we WANT — not a status report on what is built.**
> It is the canonical target: the shape the system is being brought to. **The code
> may lag it, and implementation gaps may exist temporarily** — a field the model
> declares but nothing writes yet, a label the model retires but the code still
> emits, a rule stated but not yet enforced.
>
> **Read it as the specification, not as a description of the current build.** A
> gap between this document and the code is a **work item**, never a licence to
> treat the model as wrong or the code as authoritative — the code is what gets
> changed. Conversely, do not read a capability here as present-tense fact. The
> per-field **build record** and the history of **what changed and why**
> live in **`ONTOLOGY-CHANGELOG.md`** — not here. This file is the model.
>
> **⭐ If this document and the code disagree, THIS DOCUMENT IS RIGHT and the code
> has a defect.** The single exception is a *factual* error — the model itself
> being wrong — which is corrected here and recorded in `ONTOLOGY-CHANGELOG.md`.
>
> **No issue state, no change history.** New prose here names no PR, no issue and no build status **as history**: a reference to *when* something was decided, fixed or landed belongs in `ONTOLOGY-CHANGELOG.md`, and so does a sentence reporting the state of the build. What belongs here is only *what the model is*. A reference that records **where a term or a decision lives** (`validTo`'s registration, `c_cal`) is not history and stays; replacing the ones that are is a separate change.

**Convention:** camelCase throughout. `kind` = classification tag on an entity. `predicate` = named edge between entities. Capture-path/pipeline fields keep their code spelling (snake_case, or a leading-underscore internal field) — e.g. `file_hash`, `is_episodic`, `c_cal`, `passes_frequency_gate`, `provenance_spans`, `_searchText`.

---
CRITICAL RULE: no modification to this file is allowed without explicit approval of the exact changes by Daniel Ospina.

---

## §1. Entity Types

Five core types.

| # | Type | ISO/PROV Mapping | Definition | Label |
|---|------|-------------------|------------|-------|
| 1 | **Subject** | `prov:Agent` / `org:Organization` / `foaf:Person` | Any entity that can act | Who acts |
| 2 | **Object** | `prov:Entity` / `schema:Thing` | Persistent things that exist, are produced, or are acted upon | What persists |
| 3 | **Point** | `prov:Entity` (specialized) | A node in the belief graph — claims, decisions, structural artifacts (the sanctioned user-facing gloss for a belief Point is **"claim"** — §5) | What we believe |
| 4 | **Event** | `prov:Activity` (instantiated) / `schema:Event` | Temporal occurrence — the verb. Reified middle node: (Subject)-[performs]->(Event)-[produces]->(Object) | What happened |
| 5 | **Source** | `prov:Entity` (provenance) / `pav:Source` | Provenance anchor — where content was extracted from | Where it came from |

**Core subclass model (§6):** Object has core subclasses (Project, WorkItem, Problem, tag, user, skill, tool, workflow, agreement, standard, other, strategy, plan, goal, target, indicator, outcome — the full §5 object-kind vocabulary). Subject has core subclasses (organization, team, role, legalPerson, naturalPerson, agent, other). Expansion packs declare further subclasses via `subclassOf` (§9). A **document is not an Object subclass** — it is a `:Source` (§4.4); a source's kind axis is `sourceKind` and `documentKind` is its genre.

---

## §2. Four-Ontology Model

Each layer answers a different question. All four are live mechanisms.

| Layer | Question | Entity | How it works |
|-------|----------|--------|--------------|
| **Semantic** | Who/what exists? | Subject, Object, Source (**incl. documents**) | Nouns. Standing structural relations (ownedBy, memberOf, hasPart) via plain edges. |
| **Epistemic** | What do we believe and why? | Point, Operator (IMPL/NAND + label + EP confidence), and the epistemic targets `:Subject`/`:Object`/`:Event` (§5 — objects ARE in the epistemic layer) | Operators connect epistemic targets (`:Point`, `:Subject`, `:Object`, `:Event`) — the `:Subject`/`:Object` operator endpoints are live (`#7902`); the write path admits all four. Belief strength = EP confidence, computed by propagation. **`MITIGATES` is not an operator kind** (#4937): a mitigation is a Point attached to the operator bridge it damps (`(op {is_operator:true})-[:mitigated_by]->(m)`, §3.9) — it weakens a relationship's relevance, it is not a peer operator. **Point→Event operators propagate EP under the #7813 ruling — confidence crosses all four labels, so an Event target is epistemic (§8 OVERRIDES); decision semantics remain on the Event timeline, and decisions stay non-first-class Points.** |
| **Episodic** | What happened when? | Event | Verbs. Append-only, timestamped. Reified middle node: (Subject)-[performs]->(Event)-[produces]->(Object). |
| **Procedural** | What is the current state of work? | Event + folded Object status | **Object.status is a write-through cache of lifecycle events** (ObjectRegistered→live; ObjectSuperseded→superseded + `supersededBy`; built-in connector work-item events→in_progress/completed; **a pack's per-kind `kindDefs[].statuses`/`folds` declaration for its own kinds — #2729**) — the journal/event stream is the reconstruction source for `Object.status` (§11), status is a performance cache, folded keep-first per Object (divergent re-folds never blind-overwrite — #2193 resolved). A kind that declares a lifecycle OWNS its state: the built-in connector fold does not apply to it (namespace dispatch on `ns:kind`), so `open`/`closed` cannot be silently re-spelled by the connector vocabulary (`tortoise/status_folds.py`). |

> **State-centric model (core hypothesis, 2026-08-12 — the graph stores STATE, not decisions):**
> The record is three layers. **State** — Objects/options carry their lifecycle
> (promoted/deprecated/superseded — the Episodic layer's events are the truth;
> status is a fold cache over the events — never the truth itself) and their **confidence** (derived from the
> attached Points). **Points** — the logic: statements (pointKind `statement` —
> the only extraction point kind; hypothesis folded into confidence) connected
> to the state they argue about (aboutObject); the IMPL/NAND **operators**
> among them move the object's confidence. A **mitigation** is NOT a third
> operator kind (#4937, the F1 ruling on #2552): it is a Point that attaches
> to the operator bridge whose **bearing** it modulates — `(op
> {is_operator:true})-[:mitigated_by]->(m)` — so the relationship's effective
> weight becomes `w_eff = w × m`, where `m` is a signed modulator whose neutral
> is exactly `1.0` (§3.9, the #14936 amendment: relevance is its own axis, and
> a connection can be less OR more relevant while both claims stay true). It is
> therefore not a peer in the operator menu.
> ⛔ **`m` reads the mitigation's own confidence, and that is not the same thing
> as the mitigation contributing confidence.** The mitigation **sends no EP
> message** — it is not an input to the operator's factor and never enters its
> potential — so the sentence *"it contributes no confidence of its own"* stands
> unchanged. What it does is READ its own EP confidence as an **attenuation
> scale** on its own declared effect (`ε = clamp(2 × confidence, 0, 1)`, so an
> untouched 0.5 gives the full effect, a doubted premise pulls it toward neutral
> and a refuted one to exactly 1.0). The two numbers answer different questions:
> the mitigation's Beta prior says how much the REASON is believed; `m` says how
> much of the declared modulation that belief licenses. Neither is fused into the
> other, and a boost can never be manufactured out of the reason's confidence
> alone. **Events** — what
> happened, for
> context: occurrences AND the **decision-as-event** (eventKind `decision`,
> aboutObject → the object(s) it resolved). The graph says *"this state is
> based on these reasons"* — never *"this decision was made because of these
> reasons"*. The decision dimension stays queryable as a timeline (events),
> but decisions are NOT first-class Points. Point kinds `decision`/`vision`/
> `strategy`/`plan`/`goal`/`target`/`observation`/`hypothesis`/`humanApproval`/
> `event` are LEGACY write kinds (§5). **What the extractor emits is an
> inventory of LAYERS, not a list of point kinds** — and it is this: `statement`
> Points (the only point kind it writes), `:Event` nodes, `:Object` nodes
> (`extractor_v2.CORE_OBJECT_KEYS`, including the commitment-state kinds),
> `:Subject` nodes (`extractor_v2.SUBJECTS`) and `:Source` nodes (a document is
> a `:Source`, §4.4), plus the lifecycle writes on Objects. State confidence is
> derived at
> read time from the attached Points' EP confidence (§11) — never stored
> independently on the Object.

### Structural vs Epistemic Edges

| Edge | Type | Confidence | Example |
|------|------|-----------|---------|
| performs / produces / uses / authoredBy / ownedBy / memberOf / managedBy | **Structural** (plain) | None (factual) | (:Subject "Daniel")-[performs]->(:Event), (:Object "Customer Profile")-[ownedBy]->(:Subject "Daniel") |
| Any of `:Point`/`:Subject`/`:Object`/`:Event` ↔ same (e.g. Event↔Point, Point↔Point) | **Epistemic** (operator) | EP confidence | (Event:deployFailed)-[NAND]->(Point:"deploy succeeded") · (Point:"argument for X")-[IMPL]->(Event:decision-on-X) — both propagate EP under #7813 (all four epistemic labels; the Point→Event direction is no longer write-only — §8 OVERRIDES) |

**Principle:** Operators connect epistemic targets (any of `:Point`/`:Subject`/`:Object`/`:Event` — see the §8 `OVERRIDES`); `:Subject`/`:Object` may **also** connect via plain structural edges. The `:Subject`/`:Object` operator endpoints are live (`#7902`); the write path admits all four. Evaluations of subjects (expertise, reliability) are Statements (Points) with EP confidence — not edges. Reputation is derived at query time. **`confidence` is EP's OUTPUT, not an input** — EP seeds from its own priors (`ep_alpha`/`ep_beta`) and overwrites `n.confidence` on every run, while ranking reads the persisted value as `graph_boost`; a caller who writes `confidence` asserts nothing about belief, because the next propagation replaces it.

---

## §3. Edge Topology

### §3.1 Epistemic ↔ Epistemic (Operators — `:Point`/`:Subject`/`:Object`/`:Event`)

The `:Subject`/`:Object` operator endpoints are live (`#7902`); the write path admits all four.

| Predicate | From → To | Direction | Cardinality | Standard alignment | Meaning |
|-----------|-----------|-----------|-------------|--------------------|---------|
| `IMPL` | `:Point`/`:Subject`/`:Object`/`:Event` → same | recorded per write — `->`, `<-`, `<->` or `-` | N-ary | Epistemic (EP confidence) | A supports/implies B. Direction is recorded on the write. |
| `NAND` | `:Point`/`:Subject`/`:Object`/`:Event` → same | recorded per write — `->`, `<-`, `<->` or `-` | N-ary | Epistemic (EP confidence) | A contradicts B (logically mutual — "A and B can't both be true"). `mutuallyExclusive` records `<->` ("A and B can't both be true"); `refutes` records `->` (the directed attack — attacker's truth penalizes the target, no back-pressure — #753). Direction is recorded on the write. |
| `hasPart` | Point → Point | `<->` (composition) | N-ary | Structural via operator label | A contains B (parts/whole cascade). |
| `CORRECTS` | Point → Point | unidirectional | 1→1 | — | New point **corrects/replaces** an outdated point — the shared structural replacement marker (supersession *or* invalidation, §4.7 ‡). Marks target `outdated: true`; edge disposition is **restatement-scoped** (see the shared replacement-edge semantics below — semantic edges are triaged carry/drop/pend). Created by `supersede_point` (sdk.py:4765) / `invalidate_point` (sdk.py:4654). |

> **Supersession / invalidation semantics (the shared `CORRECTS` edge):** `CORRECTS` is the structural replacement edge — both writes below create it, and only `status='superseded'` separates them (§4.7). `supersede_point(old, new)` = mark old `outdated:true` + create `(new)-[:CORRECTS]->(old)` + dispose of old's edges per the **restatement-vs-correction policy**. `invalidate_point(id, corrected_by)` = mark outdated + CORRECTS only (no edge transfer). Old point retains only the CORRECTS edge as provenance.
>
> **Structural-edge transfer is journaled + replayable (#2489):** the 2b structural-edge transfer (`extractedFrom` + snapshot-derivable `about*` edges) is journaled as flat `DirectEdgeRepoint` descriptors `{src=old_id, tgt=<replay key>, target_label, edge_type}` emitted **before** the transfer, and replayed by `rebuild_all` pass-2b (delete the pass-2 resurrection at old + create at the successor THAT SUPERSEDE NAMED — `succ[src]`, ONE HOP per descriptor, so a chain reaches its terminal node only as each hop's descriptor runs and a payload lands where live put it, NOT at `_final(src)`). The journaled set is **two families, and the pair is the rel set, not the derivable set**: (a) the **snapshot-derivable** rels — `extractedFrom`, `aboutSubject`/`aboutObject`/`aboutEvent`/`aboutDocument`/`aboutPoint` — whose edges rebuild pass-2 re-creates at old from a point's immutable `extractedFrom` prop / `aboutEntities` list, and whose descriptor is keyed by the label's NATURAL replay key (`name`, or `url` for a `:Source`); and (b) the **ID-ADDRESSED** family (`#9836`) — `aboutAction`, `wasDerivedFrom` — transferred by 2b but NOT snapshot-derivable, so before `#9836` they moved live and journalled nothing: the journal route lost the edge while the record kept its pre-supersede row. ❌ **Membership of the derivable set is not what decides whether a rel is journalled** — that conflation is the defect `#9836` closed; the deciding pair is `STRUCTURAL_REPOINT_RELS = DERIVABLE_STRUCTURAL_RELS ∪ ID_ADDRESSED_STRUCTURAL_RELS`. `aboutSource` is never snapshot-recreated AND is not in the transfer set, so it gets no descriptor on either route. **The ID-ADDRESSED family's target is addressed by the label the transfer OBSERVED, riding `target_label`** — by the node's own IDENTITY property for an epistemic node — `id`, or **`eventId` for an `:Event`** (the meeting guard's SUFFIX branch keeps `id = <candidate>`, so two distinct Events can share one `id`; `eventId` is what the record files an Event under) — never a natural key (a Point has no `name`, and `wasDerivedFrom`'s target label is not a function of the rel) and **by its `url` for a `:Source`** (a Source's identity IS its url, its record `node_key` is that url, and both routes resolve one by url — the same identity `extractedFrom`/`aboutDocument` use), with the scheme fixed per label (`ID_ADDRESSED_TARGET_ADDRESSING`), never chosen by the descriptor. Both routes resolve it the same way (`resolve_structural_target(by_id=…/by_url=…)` / `_endpoint_resolution`); "not addressable by `id`" is NOT "not addressable", and reading the id sweep's boundary as this family's boundary is exactly what left a `:Source`-targeted edge moved live and present on neither rebuild. Keys are label-scoped and resolved via the shared resolver in `projection/edges.py` (`stub_key`/`resolve_structural_target` — Subjects MERGE by `name`, Sources **and `aboutDocument`** by `url`; never `target.id`). **⚠️ A predicate's label and its key are one unit: a retargeted label with a stale key resolves to nothing and silently mis-points the rebuilt edge.** `aboutDocument` targets a `:Source` (§4.4), so it resolves by `url` — the same key a `:Source` resolves by. Full `about*` parity additionally depends on #2501 (create_point never live-wires `aboutEntities` — the only lane where 2b sees live `about*` edges is rebuild→supersede→rebuild). The 2b no-self-edge guard (target node == successor) emits a `delete_only` descriptor instead of a transfer. **The RECORD applies a 2b descriptor as the same MOVE (#9972, #9973, #10191):** `DELETE` the row at the superseded point, then `INSERT` it at the **direct successor** that supersede named — the point `superseded_by` points at (one hop, `depth = 2` of a `WITH RECURSIVE` walk over `public.point.props->>'superseded_by'`, `path`-guarded and depth-bounded) — ONE HOP per descriptor, so a chain reaches its **terminal** row only after every hop's descriptor has run: each later hop's `DELETE` removes the intermediate row exactly as live's supersede removes the intermediate edge, and the ordering that falls out is live's (a chain's LAST transfer created the final edge, two independent retired points onto one successor leave the FIRST creator's value standing) — resolving the target by the label's own REPLAY key (`name` for Subject/Object/Event, `props->>'name'` for Point, `url` **with** `document_kind IS NOT NULL` for `aboutDocument`, the canonical identity triple for `extractedFrom`) — or, for the ID-ADDRESSED family (`#9836`), by the node's own identity property (`id`; `eventId` for an `Event`) under the descriptor's `target_label` — or by its `url` when that label is `Source` (`node_key` alone, never the label's `id OR node_key` union) — via `_endpoint_resolution`, the same resolution every other edge endpoint uses, and landing NOTHING when a name is held by two or more carriers (#5509). ⛔ A `delete_only` descriptor (the no-self-edge guard) is applied as a DELETE for the ID-ADDRESSED family too: the graph deletes that edge, and the record already holds the row its `DirectEdgeCreated` fold wrote. Both halves are gated on `src` being terminal AND a destination being reachable (`_src_is_terminal`, restated in SQL), so a live re-created incarnation is a clean no-op rather than delete-then-insert churn; and the insert is `ON CONFLICT … DO NOTHING`, **never `DO UPDATE`**, because the graph's transfer carries the retired point's attributes with `ON CREATE` (`MERGE (new)-[nr:<rel>]->(t) ON CREATE SET nr += $attrs`), so an edge the successor already holds is left untouched and keeps its OWN live value (`STORAGE-ARCHITECTURE.md` §13, #9417). The descriptor carries **no successor field**: the record derives the destination from the `superseded_by` its own `PointSuperseded` record already wrote — the same hop pass-2b applies (`succ[src]`) — so the two rebuild routes agree on a linear chain, and on a CYCLIC supersede chain only in the ONE-HOP shape the PGlite `9972-cycle` case pins (a single journaled hop: both land on that hop's successor). ⚠️ They do NOT agree once a CYCLIC chain carries a descriptor per hop: the record's `path`-guarded walk hops once per descriptor and ends at the LAST hop's successor, while pass-2b's `_final` returns the first REPEATED node, so `_final(src) == src` and its create is SKIPPED — after that descriptor's delete-leg already removed the edge the previous hop created, leaving the rebuilt graph with NO edge (measured: `tests/test_pointsuperseded_rebuild.py::test_a_cycle_with_a_descriptor_per_hop_loses_the_edge_at_rebuild`). A live producer cannot emit that shape (`supersede_point` refuses the closing hop — `#2498`: a dead target cannot be re-terminalized), so every journal a live writer CAN produce keeps the journal alone sufficient (Interface A). The record never MINTS an endpoint (no stub), unlike the fold. **Pre-fix journal boundary:** descriptors exist only for supersedes journaled post-deploy — a pre-fix journal rebuilt with this consumer replays with no delete-leg, so old's pass-2 resurrection persists (rebuild does NOT repair pre-existing graphs; a #2500-style backfill is out of scope).
>
> **Restatement-vs-correction policy:** two supersede cases look alike but demand opposite edge handling, so edge disposition is decided **per edge at write time** (never silently bulk-transferred):
>
> - **Case 1 — restatement:** the new point says the same thing more precisely (better source, fixed typo, merged duplicate). Every connection still applies; edges and belief transfer — belief-preservation is asserted (eval-spec P6.1/P6.2).
> - **Case 2 — substantive correction:** the new point exists *because* a refutation landed. The refuting NAND must **not** re-attach to the successor (it motivated the change); belief recomputes structurally with the refutation gone.
> Deterministic policy is safe only for content-independent edges (identity edges like `aboutObject` when the target is unchanged; merges carry everything). Semantic edges (IMPL/NAND) route to a carry / drop / **pend** triage with the rationale stored per edge; pended edges are non-voting placeholders surfaced by the ask lane only when an answer depends on them. A refutation that motivated a correction never re-attaches; a refutation that still applies is kept.
>
> **Direction flag:** direction is recorded on the operator Point (or on the edge when no operator is present) — four values: `->`, `<-`, `<->`, `-`. It comes from the connection's semantics; the recorded value is authoritative. Operators lacking the property are read as `<->`; the legacy tokens `bidirectional` / `unidirectional` remain valid aliases.
>
> **Edge properties (IMPL/NAND — EP message state, epic 903):** these are **graph-persisted** belief-propagation messages written by `TortoiseEP._flush_cache` and read back by `_load_cache` (warm-start seed, 903-C4). They are load-bearing graph state — documented here so they are not treated as throwaway cache:
>
> | Property | Type | Written by | Meaning |
> |----------|------|-----------|---------|
> | `msg_alpha` / `msg_beta` | float | `TortoiseEP._flush_cache` (ep.py) | Forward EP message natural parameters, operator→claim slot `(op_id, claim_id, rel_type)` |
> | `back_msg_alpha` / `back_msg_beta` | float | `TortoiseEP._flush_cache` (ep.py) | Backward EP message natural parameters — separate slot for bidirectional / operator-less edges (the `back_msg_*` pair on the same edge) |
>
> **Warm-start note (903-C4):** `run(warm_start=True)` loads these graph-persisted messages as seed and skips updates whose delta ≤ fixed threshold γ; the fast path (`compute_confidence`) runs `warm_start=False` and never touches γ-skip state.
>
> **Extraction NAND direction policy (epic #909 §4.3 #5 / research addendum §1 — pipeline spec):** the EXTRACTOR explicitly sets direction per this policy:
>
> - **New-claim-attacks-existing-claim → `->`** (directed): "you now claim ¬D against D" is an attack on an existing belief — the new claim attacks the old. This is the common, measured-correct case (the one that makes contradiction surfacing work; `nand_precision` A11 measures it).
> - **Mutual restatement → `<->`**: when both claims are asserted together as mutually exclusive (e.g., the conversation itself declares "A and B can't both be true").
> - **Extraction-emitted NANDs record `->`** — extraction asserts something NEW against something EXISTING; `<->` is the rare explicit mutual case.

### §3.2 Point ↔ Entity (Cross — Semantic ↔ Epistemic)

Per-type edges (chosen over single polymorphic edge — FalkorDB matrix-per-type architecture).

| Predicate | From → To | Direction | Cardinality | Standard alignment | Meaning |
|-----------|-----------|-----------|-------------|--------------------|---------|
| `aboutSubject` | Point/Event → Subject | unidirectional | many→many | `schema:about` (typed) | What Subject this describes. A source does not carry this edge — what a source's *contents* are about is carried by the nodes extracted from it |
| `aboutObject` | Point/Event/**Session** → Object | unidirectional | many→many | `schema:about` (typed) | What Object this describes. A source does not carry this edge — see the row above |
| `aboutEvent` | Point → Event | unidirectional | many→many | `schema:about` (typed) | What Event this describes. Event is a target only — Events don't describe other Events. A source does not carry this edge |
| `aboutPoint` | Event → Point | unidirectional | many→many | `schema:about` (typed) | What Point this Event describes. Event-only edge |
| `aboutDocument` | Event → **Source** | unidirectional | many→many | `schema:about` (typed) | What document this Event is about. **⚠️ It is a distinct predicate from `aboutSource` and must not be merged with it:** `aboutDocument` is in the snapshot-derivable set (`DERIVABLE_STRUCTURAL_RELS`) and is therefore **rebuilt at the old point** by `rebuild_all` pass-2b, whereas `aboutSource` is deliberately excluded and never resurrects — merging them would silently delete that rebuild guarantee (the `#2489` replay rules are in §3.1) |
| `aboutSource` | Point/Event → Source | unidirectional | many→many | `schema:about` (typed) | What Source this describes (e.g., an evaluation of a source). Creatable via `create_edge` (#391); may coexist with `extractedFrom` when the claim's text was also retrieved from that source. **⚠️ NOT snapshot-derivable by design — it gets no replay descriptor** |
| `aboutAction` | Point → Point (legacy) | unidirectional | many→many | `schema:about` (typed) | Legacy predicate retained for pre-v3.0 Action edges (Action entity dissolved in v3.0). No automatic producer — creatable only via explicit `create_edge` (#391); endpoints are whatever the resolver finds |
| `TAGGED` | Point → Tag | unidirectional | many→many | `schema:keywords` | Free-form label on a Point. Tags are `:Tag` nodes (Object subclass, `objectKind: tag`) shared across Points via MERGE. **A user-authored Tag is first-class DATA, not a derived label** — #3856 (OD-4) settled that by what a Tag *is* (*"shared, MERGEd, first-class nodes are data"*, so *"the owner is not asked"*), which makes it durable Point content: tags survive `rebuild_all` (#2897, objective 6 "props, **tags** and EP state survive"). **Shape:** the Point's own `tags` property is the source and the `:Tag`/`TAGGED` half is **snapshot-derivable** from it (the `#2489` split, like `extractedFrom`). A LIST of names drives the edge half and is the supported form; a truthy non-list (a scalar) is stored verbatim and gets no edges, and a value the store cannot hold degrades to NO property (#7369). ⚠️ A truthy non-list (`tags` a number/string/map) leaves any EXISTING `TAGGED` edges in place — live keeps a membership whose property no longer lists it — while **`rebuild_all`** derives none from it and therefore drops that edge — ⚠️ and `rebuild(EventLog)` KEEPS it (it replays record-by-record through `apply`, so the creation's list-sync runs before the edit and no later sweep revisits it), so **live and `rebuild(EventLog)`** then hold an edge the property no longer lists; the difference is filed as **#8333** (with the one-line fix, in `_sync_tags`, that closes it). **Replay:** `_upsert_point_props` writes the property, `_upsert_point_edges` pass 2 re-derives the edges from the node's own final value, and `_revise_point` folds a tag edit *and* its explicit clear. **Live:** the SDK's `create_point`/`update_point` and that replay fold share ONE routine, `projection/edges.py::_sync_tags`. Producers: the SDK write path, hosted-api point ingestion (`hosted_api.py`), and the demo seeder (`_seed_demo_graph`) — ⚠️ the seeder is the one producer that still hand-rolls its `MERGE` loop instead of calling `_sync_tags` (the property it now writes is what makes its tags durable), and its fix is NOT retroactive for graphs seeded before #2897. Readable by tag via `TortoiseSDK.query_points_by_tag` / the MCP `tortoise_search_knowledge(mode="tag", tag=…)` surface (the `tortoise_query(tag=…)` door is ARCHIVED under #11609 lane P12; its retired alias `tortoise_query_points_by_tag` still answers). ⚠️ Doc-vs-code gap, filed as **#8325**: the node is created as `MERGE (t:Tag {name:$tag})`, so it carries **no** `:Object` label and **no** `objectKind` — the Object-subclass characterisation above is the intended model, not the implemented one. |

> **Legacy:** `aboutEntities` property → per-type `about*` edges. `_create_about_edges()` auto-detects Subject/Object from the legacy property. `schema:about` is polymorphic; we split per-type for graph performance.
>
> **Session as an aboutObject source (#1727 Slice 2, Task 12; SDK parity + durability #3664):** the capture path links `(s:Session)-[:aboutObject]->(o:Object)` and `(p:Point)-[:aboutObject]->(o:Object)` for episodic turn Points (the stored windowed turns — not LLM-extracted points), driven by a regex trigger over the conversation text (`github.com/{org}/{repo}/issues/{n}`, `{repo}#{n}`, bare `#n` with a false-positive guard). First-match per point is form-priority — the URL form before `{repo}#{n}` before bare `#n`, independent of textual position; all-matches for the Session node (deduped by target id). Name-suffix matches (org-ambiguous) link only when exactly ONE Object matches — zero or multiple ⇒ no-op, honest. Resolution is by the stable WorkItem Object id (`github-issue-{org}/{repo}-{n}` — computable only from the full URL form; suffix forms resolve by name), so aboutObject never dangles on supersede. Outcomes are tracked on the Session node (`entity_links_attempted` / `entity_links_created`) and journaled via a follow-up `SessionRecorded` so a wipe+replay restores them; the pass re-runs on index completion. **#3664:** the SDK `capture_session` ran the same pass as hosted `_capture_session_impl` (it previously did not — a self-hosted capture was an unattached island). **#4282 retired that PUBLIC name**, and the body survives as the private `TortoiseSDK._capture_session` (the PRIVATE door — see `tortoise/sdk_retired.py`), so the pass still runs on BOTH lanes; only the public spelling is gone. Edges the pass writes are journaled as an `EntityLinked` JSONL record (flat logical ids `{source_label, source_id, target_label, target_id, edge_type}`) **when the SDK is built with an `event_log_path`**; the record is folded idempotently by `FalkorProjection._fold_entity_linked`, and all four whole-journal replay engines (`rebuild_all`, and the `apply()`-based `rebuild`/`recover_from_log`/`backup.restore` JSONL fallback) defer it to a trailing sweep so a forward reference still folds; a link whose endpoint was hard-deleted after it is skipped (the record carries no `seq` — each engine pairs it with its journal position, which the hard-delete boundary is compared against), so a same-id re-creation does not resurrect the deleted link. A journal-less SDK — a hosted-lane SDK when `TORTOISE_EVENT_LOG_BASE_DIR` is unset (`_make_sdk`/`_data_sdk`; the base dir wires a per-graph `event_log_path` when set, #4240) — emits no record and the edges stay live-only (#2296). The extractor's `(claim Point)-[:aboutObject]->(Object)` edges ride the same journal **only when the resolved Object carries an `id`**; an id-less NAME-matched stub (the hosted path's `MERGE (o:Object {name:$name})` objects) is attached by a raw name-based `MERGE` that emits no `EntityLinked`, so it is live-only and does NOT survive replay. The `:Session` node's journal carrier is `SessionRecorded` (#3664) — with a journal wired, the node (and any aboutObject edge from it) is recreated on rebuild. `aboutSubject` is produced by the capture spine's subject binding: it routes §5 Subject kinds to the `:Subject` label (`is_subject_kind`) and binds Points to them with `bind_point_subjects`, the only confidence-gated `aboutSubject` producer. The Session-linking pass described here writes `aboutObject` only (see the §3.2 table).
>
> **`aboutEvent` is content-only (#1417):** the edge means "this Point describes this Event" — never "this Point was produced by this Event". Capture-path provenance (a Point produced from a session/meeting) lives on the Point's **`eventId` property** (the provenance surface, stamped by `TortoiseSDK._capture_session` (its public name retired by #4282), hosted `/v1/sessions`, and the mining path), with the full chain `(Point)-[:extractedFrom]->(Source)-[:references]->(Event)` (§3.3/§3.4). Pre-#1417 `aboutEvent`-as-provenance edges remain readable and are semantically reinterpreted (no migration); new writes must not mint them. NOTE: the D10 subject-resolution fallback (point's source-event's subject) now requires the `eventId` property — legacy aboutEvent-only points silently stop resolving that fallback (review P2).

### §3.3 Point → Source (Provenance)

| Predicate | From → To | Direction | Cardinality | Standard alignment | Meaning |
|-----------|-----------|-----------|-------------|--------------------|---------|
| `extractedFrom` | Point → Source | unidirectional | many→many | `pav:retrievedFrom` (inverse) | This claim was extracted from this source. One source backs many Points, **and one Point may be backed by several sources** (amended v3.11, #3263: the edge is written per source — a claim extracted from several sessions carries one `extractedFrom` edge each; there is no upper bound). |

### §3.4 Source → Entity (Provenance)

| Predicate | From → To | Direction | Cardinality | Standard alignment | Meaning |
|-----------|-----------|-----------|-------------|--------------------|---------|
| `references` | Source → Event/Object/Source | unidirectional | 1→many | — | The source links to / references this entity — target may be an Event, an Object, **or another Source** (producer extension in `link_source_to_entity`, #909 §4.3 #8). A document is itself a `:Source`, so it is covered by the Source target. Wired in the ingest path — the source a document arrived through is linked to it, and external artifacts referenced in a captured conversation become external Source nodes that the session Source `references` (referential chain, #909). |

`(Point)-[:extractedFrom]->(Source)-[:references]->(Entity)` — layered provenance. Source carries `sourceKind` (extensible source TYPE vocabulary — canonical list: §5 + `SOURCE_KIND_DEFAULTS`; e.g. `github_issue`, `github_pr`, `linear_card`, `linear_cycle`, `slack_message`, `document`, `agentSession`, `meeting_summary`, `meeting_transcript`, `meeting_minutes`) and `credibilityTier` (T0-T4 credibility tier — see §4.6, #398).

Connector entities (GitHub/Linear/Slack) get Source nodes at the projection choke point: `_upsert_event` (projection/entities.py) materializes `(Source {url})-[:references]->(Event {eventId})` from connector event metadata (`sourceKind` + per-entity `sourceUrl`) — #388. The gate fires only on a registered connector `sourceKind` or an explicit `sourceUrl` (never on bare `source` — mining events stay excluded); `sourceKind` is set on CREATE only — a pre-existing Source's kind is authoritative (#398 never-overwrite contract) — and re-materialization does not bump `version` (no churn on re-poll). When no per-entity URL exists, `Source.url` falls back to a container-scope string (`slack:{channel}`, `linear:{team_key}`) — the reference still resolves; the key is just coarser than a permalink. The GitHub entity path additionally wires `(Source)-[:references]->(Object {id})` via an explicit `sourceObjectId` event field (`event.object` is never used as an Object key — it is the entity title on poll/webhook paths).

### §3.5 Subject → Event → Object (Procedural)

| Predicate | From → To | Direction | Cardinality | Standard alignment | Meaning |
|-----------|-----------|-----------|-------------|--------------------|---------|
| `performs` | Subject → Event | unidirectional | N-ary | **`schema:agent` inverse** — schema.org's "direct performer or driver of the action", reversed (we go Agent→Activity) | X **did** this. The doing relation: subject executes the event. PROV has no Agent→Activity predicate (its `wasAssociatedWith` is Activity→Agent accountability); we name the performer-side verb ourselves, aligned to schema.org's performer concept. |
| `produces` | **any → Object or Point** | unidirectional | 1→many | `schema:result` (same direction) / `prov:wasGeneratedBy` inverse | Output artifact the source created — an **Object** (a report, a PR, a build) or a **decision Point** (the #531 `humanApproval` pattern: an approval Event produces the decision Point that seeds its grounding). The event→artifact shape is the **encouraged pattern, not a restriction** |
| `uses` | Event → Object | unidirectional | N-ary | **`prov:used`** (W3C: Activity→Entity, direction-identical — canonical) / `schema:instrument` for mechanisms | Input the event consumed — **including the mechanism** (skill/tool/workflow Object) that produced the output. The **actor** who performed the event is a Subject (`performs`, §3.3), not a mechanism Object |
| `wasDerivedFrom` | Object → Object | unidirectional | N-ary | `prov:wasDerivedFrom` | Entity derivation (distinct from Source provenance) |

> **One edge, two names:** `uses` (graph predicate) = `prov:used` (PROV property). Same thing — present tense in our vocabulary, past tense in PROV's. `produces` = `schema:result` (Activity→Entity, matching direction); `prov:wasGeneratedBy` names the reverse (Entity→Activity).
>
> **Mechanism provenance ("how was it produced"):** the producing mechanism is a first-class Object linked via `uses` — `(Event)-[:uses]->(Object {objectKind: skill|tool|workflow})`. The mechanism is therefore searchable and shared (finite skill set, not per-event). The **agent** that performed the event is the Subject on the `performs` edge (§5 Subject kinds, §3.3) — the asserting identity, distinct from the mechanism that ran. Mechanism *specifics* (version, model, config, pipeline hash) live in the immutable event-log record, reachable via the Event's `eventId` — they are NOT materialized as per-event graph nodes (avoids O(events) node growth at scale). Full lineage: `(Point)-[:extractedFrom]->(:Source)` — the source a point was read from, which carries the `eventId` of the Event that ingested it, reaching the log record; a session Source also `references` the document Sources it contains (`Source → Source`, §3.4). (The `references` hop is wired in the ingest path for connector entities at the `_upsert_event` choke point — since #388 — see §3.4.)

### §3.6 Subject ↔ Subject (Organisational)

| Predicate | From → To | Direction | Cardinality | Standard alignment | Meaning |
|-----------|-----------|-----------|-------------|--------------------|---------|
| `participatesIn` | Subject → Event | unidirectional | N-ary | `schema:attendee` | Subjects involved in an event, created by the event write path from the event's participant list — falling back to the event's `subject` when no explicit participants are given |
| `memberOf` | Subject → Subject | unidirectional | N-ary | `org:membership` | Membership in team/group/organization. **Canonical** — generalizable to teams, orgs, any hierarchy. |
| `managedBy` | Entity → Subject | unidirectional | N-ary | RACI Responsible | Operational responsibility |
| `ownedBy` | Entity → (**Subject \| Object**) | unidirectional (per edge) | N-ary | RACI Accountable | Accountability, data boundary. **The target is an Entity (a Subject or an Object).** With one predicate covering "a person owns a thing", "a company owns a thing" and "a holding IS a stake in a company", the predicate alone can no longer say which end owns which — so **the per-edge `direction` carries the sense**: `->` = the TARGET owns the source (`investment --ownedBy--> fund`); `<-` = the SOURCE owns the target, read as a stake in it (`investment --ownedBy--> company`). ⚠️ Accepted residual: no code validates endpoint kinds by semantics, so the ruling is carried per declaration and **reported** (by `pack_registry.effective_direction` and the pack census), not enforced. |

> **memberOf is canonical.** `get_org_structure` queried `memberOf` for membership (Subject→Subject, member→org) — it was the predicate's ONLY served reader, and **#4282 deleted it** (one of the 26 dead public `TortoiseSDK` methods, 2026-10-27). No served code queries `memberOf` now: the remaining references are an allowlist entry (`tortoise/security.py`), a rel-type docstring, registry prose and the structural-predicate note in `ep.py`. The canonicality argument therefore rests on the predicate's MODELLING (member→org is what the edge means, and the hosted auth-context seeding still writes it), not on a reader existing. `holdsRole` is retained as a distinct concept (person→role is not membership). The legacy `hasMember` predicate (org→member) remains in valid_predicates for backward compatibility with existing graph edges.

### §3.7 Object ↔ Object

| Predicate | From → To | Direction | Cardinality | Standard alignment | Meaning |
|-----------|-----------|-----------|-------------|--------------------|---------|
| `wasDerivedFrom` | Object → Object | unidirectional | N-ary | `prov:wasDerivedFrom` | Derivation |
| `hasPart` | Object → Object | `<->` | N-ary | `dcterms:hasPart` | Composition. Inverse traversal (`<-[:hasPart]-`) covers "part of" — no separate `partOf` edge. |

### §3.8 Event Edges

| Predicate | From → To | Direction | Cardinality | Standard alignment | Meaning |
|-----------|-----------|-----------|-------------|--------------------|---------|
| `performs` (in) | Subject → Event | unidirectional | N-ary | `schema:agent` inverse | Actor — who did it |
| `produces` | **any → Object or Point** | unidirectional | 1→many | `schema:result` | Output artifact — an Object, or a decision Point (#531). Event→artifact is the encouraged pattern |
| `uses` | Event → Object | unidirectional | N-ary | `prov:used` | Input consumed |
| `nextEvent` | Event → Event | unidirectional | 1→1 | — | Sequencing (Graphiti NextEpisode equivalent) — planned |
| `op: IMPL/NAND` | `:Point`/`:Subject`/`:Object`/`:Event` → same | recorded per write — `->`, `<-`, `<->` or `-` | N-ary | Epistemic | Outcome influence on belief (epistemic); Point→Event propagates EP under #7813 (an Event target is epistemic — §8 OVERRIDES). `:Subject`/`:Object` endpoints are live (`#7902`); the write path admits all four |

> **#531 — canonical Event→Point pattern (`humanApproval`):** a human approval of a planning artifact is recorded as an Event (`eventKind: humanApproval`) + a decision Point (`pointKind: humanApproval`). The Event carries occurrence provenance (approver `performs`, artifact `uses`, claim `aboutPoint`, decision `produces`); the decision Point is a live epistemic claim that seeds the grounding a-vector and receives an EP evidence prior `Beta(10,1)` so dependent claims strengthen. Fan-out is `-[:IMPL {direction: "unidirectional", label: "approvedBy"}]->` per approved claim — deliberately unidirectional so claim weakness never back-propagates into the approval. No stored `approved` status on Objects — approval is derived from the event stream at query time. Worked example (`file_human_approval`, #531):
>
> ```cypher
> (:Subject "Daniel")-[:performs]->(:Event {eventKind:"humanApproval", startedAt:T})
>   (:Event)-[:uses]->(:Object "Customer Profile CP-001")
>   (:Event)-[:aboutPoint]->(:Point "CP-001 targets SMB segment")
>   (:Event)-[:produces]->(:Point {pointKind:"humanApproval", content:"Approved: CP-001"})
> (:Point "Approved: CP-001")-[:IMPL {direction:unidirectional, label:"approvedBy"}]-> approved claim Points
> ```

### §3.9 Valid Predicate Vocabulary (code)

All structural edges must use one of (enforced in `_create_edge`):

```text
performs, produces, uses, authoredBy, ownedBy, managedBy,
hasMember, holdsRole, memberOf, reportsTo,
participatesIn, hasPart, related, dependsOn, references,
wasDerivedFrom, consideredIn, selectedIn
```

> **`consideredIn` and `selectedIn` are the two decision predicates, and they are a
> PAIR.** `(any entity)-[:consideredIn]->(:Event)` is the decision's MENU — one edge
> per option it weighed. `(any entity)-[:selectedIn]->(:Event)` is its SELECTION — one
> edge per option it chose, so zero (concluded without choosing) and several (a pool
> that ratified more than one) are both ordinary records. Both point AT the decision,
> both are plain edges with no properties, and neither carries a role: the role
> (`considered` / `selected` / `rejected`) is DERIVED from the two edges plus
> `endedAt` by `decide_wiring.participation_roles`, never stored. A selection writes
> the menu edge when it is missing — a selected option was necessarily weighed — and
> recording a selection CONCLUDES the decision, stamping `endedAt` when it is unset.
>
> **#214 (2026-08-06):** `instantiates` removed — Event→Action legacy from v2.5;
> Action was dissolved in Ontology v3.0.
>
> **Vocabulary-only edges** (valid predicates with zero producers):
> `reportsTo` (org hierarchy, Subject→Subject), `dependsOn` (pack-declared —
> dev:api dependsOn dev:database; used by `list_relations()` for kind expansion),
> and `related` — **defined below**. All three remain valid for `create_edge()`.
>
> **`related` — the neutral association link.**
>
> Use it when two things are connected and you mean nothing more than that. It says
> "these belong in the same neighbourhood" and deliberately does not say how. It is
> not support, not contradiction, not provenance, and not a way of saying "part of"
> or "reports to"; where one of those is meant, one of those links must be used.
>
> Three meanings follow, and they are what make it safe to use freely:
>
> - **It has no direction.** "A is related to B" and "B is related to A" are the
>     same statement — so it can never be used to say "A adds information to B",
>     which does have a direction.
> - **It does not chain.** A related to B, and B related to C, tells you nothing
>     directly about A and C.
> - **It is not a hierarchy.** It never substitutes for "part of", "member of" or
>     "reports to".
>
> **It carries no epistemic weight, by decision (#5025, owner ruling 2026-09-27).**
> Nothing that computes confidence may read this link: it must not be traversed when
> support is propagated (the `IMPL`/`NAND` path), and it must not be traversed when
> the system weighs how much to trust a source (`_apply_source_inheritance`, which
> reads `extractedFrom`). A structural link a confidence path walks is no longer
> neutral — it is an argument wearing a neutral name.
>
> **`related` is exempt from §8's "confidence edge attribute" row.** §8 gives a plain
> structural edge a `confidence` attribute; for `related` that attribute is **not** a
> weight, and no confidence path reads it. The two sections are consistent once read
> together: a `confidence` property may exist on the edge without the edge being an
> argument.
>
> **Where relevance is expressed: not here.** Relevance belongs on the **operator** —
> by attaching an `IMPL`/`NAND` to the operator's node. That matches the shape
> argumentation interchange uses: in AIF the *rationale for a relation* is carried by
> a **scheme node** (`RA-node`), not by the relation itself. **The analogy is
> illustrative, not authoritative** — AIF's `RA-node` is about inference-rule
> application; the point here is only that "why are these two connected" is a property
> of the node rather than of the pair. **Plain support or contradiction between two
> claims may also be an operator-less direct `IMPL`/`NAND` edge** (§8 below,
> `create_direct_edge`), so claims do **not** connect only through a scheme in this
> ontology, and the neutral link is not what makes relevance possible.
>
> **`related` — enforcement status (normative detail).** The three meanings above
> follow the SKOS Reference (W3C Recommendation): symmetric (`owl:SymmetricProperty`,
> S23); **not** transitive (§8.6.4 — "Note that `skos:related` is not a transitive
> property"); disjoint from the hierarchical relations (§8.6.10 — "fundamentally
> distinct in nature"). The same shape is the norm elsewhere: ConceptNet's
> `/r/RelatedTo` is documented as "the most general relation. There is some positive
> relationship between A and B, but ConceptNet can't determine what that relationship
> is based on the data", and is symmetric.
>
> **Declared, not machine-enforced.** Symmetry, non-transitivity and
> hierarchy-disjointness are declarations. `_VALID_EDGE_PREDICATES` is a flat
> frozenset, and **for `related`** `create_edge()` applies no symmetry, transitivity
> or disjointness logic — no test asserts those properties of `related`. (Transitivity
> logic *does* exist in the codebase for a **different** predicate: `create_edge`'s
> transitive cycle guard for `ownedBy` (`projection/edges.py:565-582`), tested by
> `test_transitive_cycle_rejected` and `test_direct_cycle_rejected`. This claim is
> scoped to `related`.)
>
> **The durability half IS enforced — the confidence half is NOT.** What is enforced
> is *transfer and replay*: `related` is in **neither** `DERIVABLE_STRUCTURAL_RELS`
> (no replay descriptor) **nor** `SUPERSEDE_STRUCTURAL_RELS` (a supersede does not
> transfer it — it stays at the old point), pinned by
> `tests/test_dry_run_preview.py` ("in NO transfer leg") and
> `test_related_is_neutral_by_construction` (#5547). **These two sets govern
> durability, not weight** — do not read their enforcement as the rule above being
> true in the code.
>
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
> this change only brings the traversal into line with the #5025 decision above.)*
>
> **Wiring a producer requires revisiting both sets first.** Per #2489 a predicate's
> label and its replay key are one unit: `STRUCTURAL_REL_LABELS` holds the target
> label and the replay-key selection sits beside it in `stub_key`, so the two must
> move together, and the replay branch keys on `etype in DERIVABLE_STRUCTURAL_RELS`.

Epistemic edges (operators): `IMPL`, `NAND` (+ semantic label).

> **The operator-label declared vocabulary (#7551).** A `label` passed to
> `create_operator` / `tortoise_create_operator` is **declared** — written without an
> `undeclared_relation` warning — when it is `IMPL`/`NAND`, a value of the §8 Layer-2 semantics
> vocabulary, or a predicate an installed pack declares. The declared set is the **union** of
> those three, and it is **derived** (`pack_registry.CORE_OPERATOR_LABELS`), never
> re-transcribed, so it cannot drift from §8's table. **Declaredness is not shape:** the §8
> reification table governs which edges *ought* to carry an operator, and an undeclared label
> still warns without blocking (warn-not-block, #1934). A **retired** spelling (`opposes`,
> `holds`, `funds` — the transition map) is deliberately **not** declared, so it keeps warning and
> the caller learns the canonical word. **`produces` is not one of them**: it is a
> Layer-2 meaning (§8), so it is declared and does not warn — the transition map is the authority
> for that list, and `produces` left it when it became a meaning (#11083). `measures` is declared
> nowhere and
> was never a §8 meaning — it was invented by a lane that could find no reachable declared
> predicate, which is what this statement exists to prevent.

Mitigation edge: `mitigated_by` — Point → Point (operator → mitigation Point), written by `mitigate_operator` (`TortoiseSDK.mitigate_operator`): `(op:Point {is_operator:true})-[:mitigated_by]->(m:Point)`, with the mitigation Point back-linking `-[:IMPL]->` the operator (#909 §4.3 #7 — registered).

> **Hard rule (#2315, pinned 2026-09-07):** a `mitigated_by` edge can ONLY
> originate from an `is_operator:true` Point. `mitigate_operator` is the
> SINGLE writer gate and enforces it (raises on non-operators); generic
> `create_edge` cannot write the predicate (its allowlist is the §3.9 set
> above, which excludes `mitigated_by`); rebuild/commit paths route through
> `mitigate_operator`. A raw graph write that attaches `mitigated_by` to a
> non-operator violates the ontology — no EP factor ever reads it (factor
> extraction addresses operators only), so such an edge would be dead
> structure.
>
> **Modulator semantics (#14936, owner ruling 2026-12-09 — SUPERSEDING the
> #2315 graded-dampener band):** a mitigation is a signed **modulator** of the
> operator's relevance, and `w_eff = w × m` in `compute_operator_weight`
> (tortoise/weights.py is still the single source of the convention, and §8 still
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
> (§ State-centric model above, which is where the "contributes no confidence of
> its own" rule is stated and kept).

About edges: `aboutSubject`, `aboutObject`, `aboutEvent`, `aboutPoint`, `aboutDocument`, `aboutSource` (Point/Event → Source — `aboutDocument` targets `:Source`), `aboutAction` (legacy).

---

## §4. Entity Metadata

> Columns: ISO/PROV/DC = standard alignment. Only the live field set is listed — legacy JSONL-only fields are dropped from the ontology. The per-field **build record** is in `ONTOLOGY-CHANGELOG.md`.

### §4.1 Point

| Field | Type | Required | ISO/PROV/DC | Meaning |
|-------|------|----------|-------------|---------|
| `id` | ULID | ✅ | `dc:identifier` | Unique identifier — ULID preferred (`create_point`); content-addressed `pt_<sha>` ids are a **sanctioned id form** (deterministic — the commit endpoint's idempotency anchor, #909 §4.3 #10) |
| `content` | string | ✅ | `schema:text` | The claim text |
| `pointKind` | string | ✅ | — | Classification tag — extraction writes `statement` (option B); decision/vision/strategy/plan/goal/target/observation/hypothesis/humanApproval/event are legacy write kinds (§5) + pack pointKinds |
| `is_operator` | bool | — | — | true for operator Points |
| `op_type` | string | — | — | IMPL / NAND (operator Points only) |
| `status` | string | — | `pav:status` | Lifecycle: **`draft`, `live`, `deprecated`, `superseded`** — one closed set of four for every knowledge kind (#11824; target model in `docs/plans/2026-11-15-state-lifecycle-and-pipelines.md`). **challenged is a derived condition** (presence of a NAND operator edge on a live point), not a stored status (§5). `draft` is inert for computation; `deprecated` (ended, nothing replaced it) and `superseded` (ended, replacement named) are terminal, and the legacy `outdated=true` flag is terminal too (#2498). `retracted`, `outdated` and `archived` are **no longer lifecycle words**: a retraction or invalidation ends the claim as `deprecated`, `archived` is a synonym of `deprecated` accepted on write and stored as `deprecated`, and all three survive only as read deltas over stored data (#12855) |
| `confidence` | float 0..1 | — | — | EP posterior mean, computed by propagation |
| `c_cal` | float 0..1 | — | — | Calibrated confidence — calibrated counterpart to the EP posterior `confidence` (registered #909 §4.3 #11; written by the calibrated pipeline, slice 5+) |
| `quote` | string ≤200 | — | — | Provenance quote — the source text this claim was drawn from; payload-level metadata today (SDK extraction path / EventAPI `provenance()` payloads — extractor.py, api.py), stored Point property per #909 §4.3 #11 (secret-scanned) |
| `when` | ISO date ≤40 | — | `prov:atTime` | Occurrence-time anchor — the conversation date a state-change/decision/date-bearing fact is "as of"; "" = undated (registered #1533 E1; written by extractor_v2 S5 from the session-date-anchored prompts; absent on timeless durable beliefs) |
| `authoredBy` | SubjectID | — | `dc:creator` | Who created the claim |
| `validFrom` | ISO8601 | — | `prov:generatedAtTime` | Valid-time **start** — populated by the date-carrying write paths only (the hosted commit path sets it from the payload `when`; mining W-4 from the session date). Mining W-4's undated leg (`ConversationMiner._temporal_wire`, #3654) writes **no** `validFrom` — **absent ⇒ open/unbounded start** (`get_historical_knowledge`), never a start synthesized from the write wall clock. The `validFrom` → `createdAt` chain is a **render fallback** (`_render_date`), never a create-time stamp. §4.7 |
| `validTo` | ISO8601 | — | `prov:invalidatedAtTime` | Valid-time **end** — `supersede_point` stamps the successor's `validFrom` **when it carries one**; an undated successor falls back to its `createdAt`, then to `now` (monotone — never a gap), so the windows are exactly contiguous **only for a dated successor**. `invalidate_point` instead stamps `validTo = now` (no successor ⇒ no contiguity), and refuses with `ValueError` when a stored `validFrom` is after `now` — `retract_point` is the window-agnostic route (#5358). A `valid_from` **kwarg** is refused when it disagrees with a successor that **carries** a stored `validFrom` (same instant required, else `ValueError` before any write — §4.7). A successor whose resolved start is **parseable** and sorts **strictly before the predecessor's own parseable `validFrom`** is refused outright (`ValueError`, same measure, before any write — an inverted window is satisfiable by no query instant) (#4021). A bound that is present but **unorderable** on EITHER side is not compared: it names no instant, so a refusal would rest on a lexicographic accident rather than a comparison (`_assert_window_start_not_inverted` makes the same choice for `invalidate_point`), and the orderability residual is closed on the write path (#5360) — an unorderable resolved bound is normalised to an orderable instant rather than persisted, with ONE deliberate exemption: a NUMERIC `valid_from` kwarg, which is `str()`-ed and left unorderable, so `_covers` still cannot order that window end. §4.7 |
| `expiredAt` | ISO8601 | — | — | Transaction-time expiry — **when our record stopped being current** (termination), not *why* it did. Written by both `supersede_point` (replaced by a successor) and `invalidate_point` (withdrawn) — **the timestamp alone cannot tell the two apart**. Supersession is a separate fact: Points carry it as `status='superseded'` (Point has no `supersededAt`); the `outdated` flag + `CORRECTS` edge are shared with `invalidate_point` and do **not** distinguish the two. See §4.7. |
| `createdAt` / `updatedAt` | ISO8601 | ✅ | `dc:created` / `dc:modified` | Timestamps |
| `lastDreamedAt` | ISO8601 UTC | — | — | Freshness stamp — timestamp of the last EP write-back that **converged** on this claim (epic 903). NULL = never dreamed — **ranks STALEST** in the stale-first scheduler (first-deploy/legacy/crash-mid-pass graphs drain across passes). Non-operator claims only (operators excluded from ranking/stamping). Written **atomically with `confidence`** in the dream write-back (single UNWIND — the write-back's own fields lastDreamedAt+updatedAt are all-or-nothing; `confidence` is also flushed independently by `ep.run`'s `_flush_cache`, per the epic plan's redundancy note); failed/non-converged runs never update it; operator-less claims get a trivial stamp via the scan path. Indexed via the plain `:Point(lastDreamedAt)` index, created idempotently at init on ALL engines — `is_operator` is never indexed (#522 embedded stale bool type table; #3154 docker/server `GRAPH.COPY` drops the `false` postings of a copied boolean RANGE index, zeroing `is_operator = false` on copies whose index set carries it, and leaving the copy destination unable to rebuild it) |
| `embedding` | vector | — | — | Semantic embedding (FTS + vector search) |
| `speaker` | string | — | — | Role tag on episodic turn Points (user/assistant/…) — written by the ONE shared turn store (`tortoise/sdk.py::_TURN_WRITE_CYPHER`, #3086), so hosted capture (`POST /v1/sessions`) writes it, and so does the SDK — `TortoiseSDK.capture_session` until **#4282 retired that public name**, and `TortoiseSDK._capture_session` (private) since, which is the same body and the same shared primitive, so BOTH lanes still write it. The earlier claim that the SDK writes it alone was false (#3554) |
| `is_episodic` | bool | — | — | Quota exemption discriminator — true on episodic turn Points from the regex capture path (the `points` branch counts non-episodic only, #909 §4.3 #13/§4.4; legacy nodes lack the flag — one-query backfill migration ships with #947) |
| `goalState` | string | — | — | A goal's **achievement** state — a CLOSED vocabulary (`met`, `active`, `blocked`, `unmet`, `superseded`, `abandoned`), validated at the SDK write boundary (`GOAL_STATE_VALUES`, #7856). `guideline` is **not** an achievement: whether a goal is directional is a question about **priority**, and it is unassigned (#11824). The two endings are the lifecycle's endings on this axis — `abandoned` is `deprecated` for a goal, `superseded` is `superseded` — and a write whose ending disagrees with `status` is refused. **Separate from `status`** (the draft/live lifecycle): `status` says whether a goal is promoted for use, `goalState` says whether it is met. `None` clears. Only meaningful on `goal`/`target`/`strategy`/`plan` points (§5) |

**Values.** A *value* is a number plus a reference, kept as flat sibling properties on the entity that carries it (WS-C §2.1; realised in `tortoise/money.py`). It carries no confidence, no embedding and no numeric index — it is found by its entity, not by similarity. The reference's standard decides the fields: for **money**, ISO 4217 — `amountMinor` (integer minor units, never a float), `currency` (alpha-3, per amount, never a graph default), `minorUnitExponent` (checked against the pinned table), plus `verbatim` (the source text, required only where the value was derived from prose). Percent, ratio, duration and quantity are declared value shapes with no storing implementation yet (`tortoise/pack_values.py`); **a date is not a value shape** — it is the valid-time slot (§4.7). A value's raw detail may live outside the graph, addressed by `:Source`; the graph records the observation and the crossing, never the series.

> ⚠️ **Status note on the clause above (2026-11-11, same change).** The sentence *"Percent, ratio, duration and quantity are declared value shapes with no storing implementation yet"* was written at approval and is now half-superseded by the change that carried it: **percent has a storing shape** since #11915 (`tortoise/percent.py` — `basisPoints` int 0–10000, plus `verbatim` only where the value came from prose, validated at the SDK's one props intake and at the journal-payload seam exactly as `money` is). Read that clause as naming **ratio, duration and quantity** as the shapes still without one. The approved sentence is left as approved and corrected here rather than rewritten — a dated status note is the record; rewriting an owner-approved clause is a new decision.

### §4.2 Subject

| Field | Type | Required | ISO/PROV/DC | Meaning |
|-------|------|----------|-------------|---------|
| `id` | string | ✅ | `dc:identifier` | Canonical identifier |
| `name` | string | ✅ | `foaf:name` / `schema:name` | Human-readable name |
| `subjectKind` | string | ✅ | `dcterms:type` | organization, team, role, legalPerson, naturalPerson, agent, other |
| `status` | string | — | `pav:status` | Lifecycle: `draft`, `live`, `deprecated`, `superseded` — `archived` is accepted on write as a synonym of `deprecated` and stored as `deprecated` (#11824). **Projection-owned since #1423** — the Subject twin of the Object status cache (§11: the journal is the reconstruction source, the property is a cache). `_upsert_subject` SEEDS it ON CREATE (`status=coalesce($st,'live')`) and `status` ∈ `_SUBJECT_HANDLED`, so `_persist_extra_props` never rewrites it on MATCH — the #1350/#2194 clobber guard ported to Subject (before #1423 `status` rode the extras lane, which applies ON MATCH, so a **re-mention of a superseded team/role/person reset it to `live` live-side while replay kept the supersession** — the #2193 live≠replay class, pinned by `tests/test_subject_supersession_1423.py`). Supersession folds through the generic entity surface: `commit_ops.apply_supersessions` writes `status`/`supersededBy`/`supersededAt` and journals `EntityMutated op="supersede"`, which the ONE `SET n += $state` arm replays in all four engines. **Write side (review P1)**: `create_entity`/`update_entity` validate a Subject `status` against `commit_ops.SUBJECT_STATUS_VALUES` (this §4.2 lifecycle) and raise for anything else, so an undeclared value (e.g. `dead`) can neither be stored nor leak. Read side: `commit_ops.SUBJECT_TERMINAL_STATUSES` (superseded / deprecated / archived / retracted — `retracted` is not among the §4.2 declared verbs and the write guard REFUSES it, but the read set is the NET for a state a legacy/pre-fix SDK or a raw producer may already have stored, on the Object family's own precedent (#2977), where a read vocabulary kept `retracted` with no in-tree writer) excludes terminal Subjects from the four retrieval legs by default |
| `supersededBy` / `supersededAt` | string / ISO8601 | — | — | #1423: successor NAME (stored verbatim) and the fold instant, written together with `status='superseded'` by the subject supersession lane. Carried in the journaled `EntityMutated` `state` map, so a wipe+rebuild restores the ORIGINAL instant rather than a rebuild-time one — the #2164-P4 drift class the Object twin still exhibits (`_fold_object_superseded` falls back to `now` on the live path while replay reads the journaled `ts`). Absent on non-superseded Subjects |
| `validFrom` / `validTo` | ISO8601 | — | `prov:generatedAtTime` / `prov:invalidatedAtTime` | Valid-time window — when the Subject held in the world (declared §4.7, #3642) |
| `expiredAt` | ISO8601 | — | — | Transaction-time expiry — when our record of the Subject stopped being current (declared §4.7, #3642) |
| `createdAt` | ISO8601 | ✅ | `dc:created` | Timestamp (set ON CREATE; adopted ON MATCH only when absent — #2295) |
| `updatedAt` | ISO8601 | — | `dc:modified` | **Not written by `_upsert_subject`** — planned follow-up |

> **Subject registration durability (#2295)** — SDK-created Subjects (`create_entity("subject")`, the capture/entity write path) journal a `SubjectAdded` event on their FIRST canonical registration **when the SDK is built with an `event_log_path`** (probe-gated on the deterministic `sub-<sha26(name)>` id + name — a canonical re-mention after the fix never double-journals; a probe failure fails open to a replay-safe duplicate line; an EventAPI `add_subject` mention under a random ulid between SDK creates re-ids the live node and double-registers by design — `EventAPI.add_subject` has no canonical-id override — it accepts `name`/`subject_kind` and mints a fresh `ulid()` (`tortoise/api.py:403`)), so SDK-created Subjects survive `rebuild_all` (the JSONL event stream is the rebuild source; replay consumers pre-date the fix because EventAPI always journaled). Byte-identity is **node-property scope**: Subject org/ownership edges ride the mirror but replay wires node properties only (EventAPI-parity). **Residual non-durable classes**: pre-#2295 journals (no backfill), unjournaled/legacy raw producers and journal-less SDK instances sharing the graph, deleted Subjects — `_delete_entity` leaves no tombstone, so a deleted Subject **resurrects** on the next rebuild and delete→recreate's replay first-wins the earlier incarnation's `createdAt`; and an EventAPI-first-then-SDK create (separate logs) replays a synthesized `createdAt` that differs from the live adopted node's pre-existing value under existing-wins (#2296 scope hook: the durability write-surface invariant must cover the delete side of the lifecycle + the Object/Subject loss backstop). EventAPI `add_subject` remains a separate unconditional producer (random-ulid, #1918). **Reserved-name narrowing**: `point`/`payload` props passed to an SDK Subject create are dropped (unconditional, both lanes — Event-precedent parity, #2061/#2194); they are `_emit_event`-reserved kwargs and must never reach the journal mirror or live node. `is_episodic` is NOT a registered Subject quota discriminator (the §4.7 cell is `—`), but the internal `create_entity(..., is_episodic=)` extras lane does round-trip it on SDK-created Subjects (pinned by the #2295 suite test 1) — same extras quirk as Object.
>
> **Why no `subjectStatus`?** PROV-O, W3C ORG, and FOAF model agent existence temporally (`validFrom`/`validTo`) with termination events, not status enumerations. A simple shared `status` covers "is this team active?" while Events capture the how/why of changes.

### §4.3 Object

| Field | Type | Required | ISO/PROV/DC | Meaning |
|-------|------|----------|-------------|---------|
| `id` | string | ✅ | `dc:identifier` | Canonical identifier |
| `name` | string | ✅ | `schema:name` | Human-readable name (`_upsert_object` writes `title`; `name` aliased) |
| `objectKind` | string | ✅ | — | The §5 object-kind vocabulary (Project, WorkItem, Problem, tag, user, skill, tool, workflow, agreement, standard, other, strategy, plan, goal, target, indicator, outcome) + pack objectKinds |
| `title` | string | — | `dc:title` | Display title (what `_upsert_object` actually stores) |
| `status` | string | — | `pav:status` | Write-through cache of lifecycle events (ObjectRegistered→live; ObjectSuperseded→superseded + `supersededBy` + `supersededAt`; built-in connector work-item events→in_progress/completed; **pack-declared `kindDefs[].statuses`/`folds` for the pack's own kinds — #2729**, dispatched on the namespaced kind and suppressed for built-in folds once a kind declares a lifecycle) — **the event stream is the reconstruction source for `Object.status` (§11 cache doctrine); the property is a performance cache, folded keep-first per Object (divergent re-folds never blind-overwrite — #2193 resolved)**. **Core Object types accept `draft`, `live`, `deprecated`, `superseded` (#11824); an Object created without a status stores none and reads as `live` (#9974 R1 — never a fabricated `live` write). `superseded` means replaced: it names the successor; `deprecated` is ended with nothing replacing it and needs no successor — `archived` is accepted as its synonym on write and stored as `deprecated`. A journal rebuild is unchanged and still restores a supersession recorded without a successor. `in_progress` and `completed` are **positions, not lifecycle words** — they become stages of the kind's declared pipeline (`pipelineStageId`, #2792), and the built-in connector folds that write them target those stages. `outdated` and `retracted` are not Object lifecycle words and are not retained. Pack-declared kinds validate against their own declared words, which become their pipeline stages rather than a wider status list (#11824).** |
| `supersededAt` | ISO8601 | — | — | The fold TIMESTAMP written by the supersession fold (`apply_supersessions` / `ObjectSuperseded` projection, pinned after the fold via `SET o.supersededAt` for byte-reproducible state headers). R17 P3-1 (#2165): `supersededAt` is the connected-assembly state-header's date source — **byte-golden renders depend on it being a pinned story date, never a wall-clock fold time** (Task-1 fixture pins `2026-09-01T00:00:00Z`). Absent on non-superseded Objects. A separate fact from `expiredAt` — "replaced by a successor" and "our record stopped being current" are independent, and both can apply (§4.7). |
| `supersededBy` | string | — | — | Successor name written by the supersession fold (see `status`); the connected-assembly successor probe verifies a VISIBLE (non-recall-excluded) Object exists before rendering a full supersession clause — a never-created / excluded / empty successor renders a NAME-ONLY annotation, never a fabricated link (R12/C6, #2165 Task 5). |
| `validFrom` / `validTo` | ISO8601 | — | `prov:generatedAtTime` / `prov:invalidatedAtTime` | Valid-time window — when the Object held in the world (declared §4.7, #3642) |
| `expiredAt` | ISO8601 | — | — | Transaction-time expiry — when our record of the Object stopped being current. **Separate from `supersededAt`** (see that row; §4.7) |
| `createdAt` | ISO8601 | ✅ | `dc:created` | Timestamp (set ON CREATE; adopted ON MATCH only when absent — #2194) |
| `updatedAt` | ISO8601 | — | `dc:modified` | **Not written by `_upsert_object`** — planned follow-up |
| `passes_frequency_gate` | bool | — | — | S5 frequency-gate result flag — false entities are still written, flagged (registered #909 §4.3 #12; planned for the capture path, slice 5+) |
| `goalState` | string | — | — | A goal's **achievement** state — a CLOSED vocabulary (`met`, `active`, `blocked`, `unmet`, `superseded`, `abandoned`), validated at the SDK write boundary (`GOAL_STATE_VALUES`, #7856). `guideline` is **not** an achievement: whether a goal is directional is a question about **priority**, and it is unassigned (#11824). The two endings are the lifecycle's endings on this axis — `abandoned` is `deprecated` for a goal, `superseded` is `superseded` — and a write whose ending disagrees with `status` is refused. **Separate from `status`** (the lifecycle cache, above): `status` says whether the Object is current, `goalState` says whether the goal is met. `None` clears |

> **Responsibility fields (authoredBy / ownedBy / managedBy) are EDGES, not node properties** — see §3.5-3.6. `_upsert_object` does not store them as properties; they exist as graph edges to Subject nodes.
>
> **Object registration durability (#2194)** — SDK-created Objects (`create_entity("object")`, the capture/entity write path) journal an `ObjectRegistered` event on their FIRST canonical registration **when the SDK is built with an `event_log_path`** (probe-gated on the deterministic `obj-<sha26(name)>` id + name — a canonical re-mention after the fix never double-journals; a probe failure fails open to a replay-safe duplicate line, and an EventAPI `add_object` mention under a non-canonical ulid followed by an SDK create of the same name double-registers by design), so capture-created Objects and their `ObjectSuperseded` folds survive `rebuild_all` (the JSONL event stream is the rebuild source). **Subjects ride the same probe-gated design since #2295 (see the §4.2 note).** Byte-identity is **node-property scope**: `authoredBy`/`ownedBy`/`managedBy` ride the mirror but replay wires node properties only — responsibility edges are not durable for Object replay (EventAPI-parity, §3.5 edges). **Residual non-durable classes** (they apply without journaling, or were never registered — dropped by rebuild without a warning unless a fold references them): pre-#2194 journals (no backfill), unjournaled/legacy raw producers and journal-less SDK instances sharing the graph, and deleted Objects — `_delete_entity` leaves no tombstone, so a deleted Object **resurrects** on the next rebuild and a delete→recreate's replay first-wins the earlier incarnation's `createdAt`/fold state over the live one (#2296 scope hook: the durability write-surface invariant must cover the delete side of the lifecycle). EventAPI `add_object` remains a separate unconditional producer. **Reserved-name narrowing**: `point`/`payload` props passed to an SDK Object create are dropped (unconditional, both lanes — Event-precedent parity, #2061); they are `_emit_event`-reserved kwargs and must never reach the journal mirror or live node. **createdAt synthesis**: first-registration Object creates synthesize `createdAt` pre-apply when the event carries none OR an explicit `None` (the is-None gate — #2309 review hardening, mirrored for Subjects in #2295) so live == journal == replay; re-mentions and journal-less SDKs keep the projection's `coalesce($now)` behavior.

### §4.4 Document — a source, not an entity

A document is a **`:Source`** (§4.6). Its bytes live **outside the graph**, reached through the source; the Points, Events and claims **extracted** from it carry the epistemic weight, and `extractedFrom` ties each extracted Point to the source it was read from.

**A source's fields and its versioning rules are in §4.6.** This section states only what is specific to a document.

**A document is a `:Source` — and it stays TWO nodes (`#5142`).** D10 preserves node
TOPOLOGY: the document node (`url = <document id>`) remains **distinct** from the corpus
`#205` provenance Source (`url = source_url`). **The collapse is deliberately DEFERRED, not
done** — merging the two turns the `(corpus Source)-[:references]->(document Source)` edge
into a dropped self-loop, and the index-completeness gate's `edge` clause then reports every
doc unit **incomplete forever**. Read *"a document is a `:Source`"* as **a label and a field
model**, never as an invitation to merge the two nodes. The reasoning is pinned in
`tortoise/projection/entities.py::_upsert_document` and in the epic's test-design doc
(`docs/epics/2026-09-24-5088-d10-fold/01-test-design.md`, the *Idempotency* clause).

> **OVERRIDES:** the common *"one node per source"* default — collapsing a document and
> its provenance source onto a single node — **the document node and the corpus source stay
> two `:Source` nodes**, because the collapse drops the `references` edge as a self-loop and
> leaves every doc unit permanently incomplete for the index-completeness gate. A deliberate,
> **deferred** decision (#5013 §4.4 · #5088 · `OVERRIDES:` posted on #5013), not an accident
> of history.

**The self-loop is now refused at the writer, and that does not lift the deferral (`#5151`).**
`link_source_to_entity` (`tortoise/projection/edges.py`) writes NO `references` edge when a
`Source` target resolves to the same node as the source — the node is still merged, only the
degenerate edge is suppressed — so a caller that hands it colliding keys can no longer mint
`(:Source {url:'X'})-[:references]->(:Source {url:'X'})`. That guard makes the *edge* safe; it
does **not** merge the two nodes, because the collapse's cost in the deferred decision above is
node TOPOLOGY (two addresses for one document), not merely the edge.

**`documentKind` — the genre axis.** When `sourceKind: document`, `documentKind` names the **genre** of the document. The core vocabulary and the pack extension point are in **§5** (single home).

**`documentKind` is not `sourceKind`.** `sourceKind` answers *what kind of source this is* (`document`, `conversation`, `github_issue`, `agentSession` — the full vocabulary is in §5); `documentKind` answers *what genre of document it is*. Different questions — **neither absorbs the other**.

**Liveness is a read, not a field.** *"Is this source still good?"* is answered from the entities extracted from it — high confidence, not superseded, not under a `NAND`. **The source inherits its health from its contents**, so nothing is stored to keep in sync and nothing can drift from the graph it describes.

**`doc_status` is RETIRED, not absent — a surviving one is READ, and `captured`/`extracted` outrank `needs_extraction`.** D10 removed the field from the write path: the post-D10 fold never sets it, and completion **REMOVEs** it (`SET s.needs_extraction = false REMOVE s.doc_status`), so a node this product writes today carries none. Retiring a field does not delete the data already on disk, so **both extraction readers honour a `doc_status` they find**, in this order: `captured` ⇒ pending (even beside the pre-D10 writer's boilerplate `needs_extraction: false`); `extracted` ⇒ done (even beside a stale `needs_extraction: true`); an explicit `needs_extraction: true` ⇒ pending (read *before* the generic retired-value arm, so a `draft` node carrying it is still discovered); any other retired value (`draft`) ⇒ pending for `--upgrade` **only** — `--upgrade-all` does not select it and `--include-unstamped` does not change that, since that flag widens only the *no-property* arm. With no `doc_status` and no `needs_extraction`, an **ABSENT** value is "no claim", never "done". So read absence of `doc_status` as *nothing retired to honour*, never as *the strongest possible signal* — that inversion is exactly the defect #5140 fixed.

**Currency is also a read, and it needs an anchor.** Whether the extracted Points are *about the current content* is decided by the **version recorded on the extraction link** against the source's current version (§4.6) — not by any stored flag.

**`content` is not a graph property.** A document's bytes live in raw storage (D30, §2); the graph holds the entity that references them, never the text.

> **(#2726) Meeting capture — Document ↔ Source pairing (TARGET STATE, writer
> not yet wired):** once the capture/index writer emits the new kinds, a
> captured meeting will land as a Document (`documentKind: transcript` for the
> raw `meeting_transcript` capture; `documentKind: meetingNotes` for structured
> `meeting_minutes`) whose provenance Source carries the matching `sourceKind`
> (`meeting_transcript` / `meeting_minutes` — §4.6/§5). Both Source kinds
> register NEUTRAL (no credibility inheritance); the tier question is deferred
> to #398. TODAY the index/classifier path still emits `meeting_summary` for a
> classified meeting file (`CLASSIFIER_TO_SOURCE_KIND`) — wiring the two new
> kinds into that writer is deliberately out of #2726's scope (registration +
> validation only), so `meeting_summary` remains the kind actually written.

### §4.5 Event

| Field | Type | Required | ISO/PROV/DC | Meaning |
|-------|------|----------|-------------|---------|
| `eventId` | ULID / content-addressed | ✅ | `dc:identifier` | Unique occurrence ID — ULID by default; the **agentSession Event uses a content-addressed form** (hash of session_id + captured_at — deterministic MERGE anchor, #909 §4.3 #3) |
| `eventKind` | string | ✅ | — | Core vocabulary in **§5** (meeting, decision, deployment, turn, humanApproval, …) + pack eventKinds |
| `format` | string | — | `dc:format` | Storage format (jsonl default, markdown) |
| `startedAt` / `endedAt` | ISO8601 | — | `prov:startedAtTime` / `schema:startDate` | Valid-time extent — Event's **named alias** of `validFrom`/`validTo` (§4.7), not a distinct axis |
| `status` | `draft` \| `live` \| `deprecated` \| `superseded` | — | — | **The lifecycle word — a projection-owned state field since #15147.** The same closed four-word vocabulary every knowledge kind carries (§4.1/§4.2/§4.3), written through `lifecycle_vocabulary.read_caller_status`. Absent READS `live`. It says whether the RECORD is current — never that the occurrence did not happen — and it is **never the whole state**: `endedAt` decides whether the record finished, and its `selectedIn` edges decide what it chose (see *the decision state table* below) |
| `capturedAt` | ISO8601 | — | — | Event's **transaction-time start** (§4.7) — when our record of the occurrence was captured, the bi-temporal complement to `startedAt`/`endedAt` (valid time). Registered #909 §4.3 #2; written on `AgentSession` (+ extracted-occurrence) Events by the hosted capture/commit endpoint and the session indexer; not yet on every Event write path |
| `started_at` | ISO date ≤40 | — | `prov:startedAtTime` | **Payload-level** valid time on extracted-occurrence events (E1, #1533): the extractor emits it from the session-date anchor; graph property stays `startedAt` (coalesce `started_at → captured_at → now` server-side). Registered #1533 E1; the extractor path gates it via `_valid_iso_date` |
| `subject` | SubjectID | — | `prov:wasAssociatedWith` (inverse) | Who performed the event (mirrors `performs` edge) |
| `object_name` / `object_type` | string | — | `prov:used` | What was acted on / produced |
| `file_hash` | string | — | — | SHA-256 of the file's UTF-8 text content (text-mode, universal newlines — CRLF-immune; #330/#900) |
| `is_episodic` | bool | — | — | Quota exemption discriminator — true on capture-path episodic Events (registered #909 §4.3 #13; planned for the capture path, slice 5+) |

> **agentSession Event (#909 §4.3 #1):** the canonical eventKind for session-capture Events is **`AgentSession`** — EXACT code spelling (capital A; sdk.py `ingest_corpus`, session_indexer.py); `sessionCaptured` (the core kind still written by the regex capture path) is an **alias of the same concept** — both remain valid kinds, **no migration**. The capture graph's `:Session` node (session container, `CONTAINS` → turn Points) also carries `is_episodic: true` — the quota `sessions` branch counts `MATCH (s:Session)` (plan §4.4, slice 2).

**An `:Event` carries the lifecycle word like every knowledge kind (§4.1).** What is specific to an event is its
**extent**: `startedAt` and `endedAt` bound when it began and ended. A `decision` additionally carries `selectedIn` edges — one per option it chose, zero or more,
and its legal states are the table in §5, plus the all-absent record a legacy write may still carry.

**Editing an event never changes its `status`.** A correction to what happened edits the event's content and times.
Whether the record still stands is its `status` — `draft`, `live`, `deprecated` or `superseded` — and that is written
by a lifecycle write, not by an edit; a replacement writes `superseded` on the earlier decision, plus `endedAt` if it
had not ended, so a replaced decision is findable as replaced. Correcting content that changes what the record
supports marks the belief network for recalculation.

> ⚠️ **Status note on the clause above (2026-12-09, same change).** The closing requirement — *"Correcting content
> that changes what the record supports marks the belief network for recalculation"* — is the **target state, not
> the behaviour**: a content correction lands on `_update_entity`, and that door never calls `_mark_dirty`, so belief
> that depended on what the record said is left unmarked. `tortoise/ep.py`'s `SCENARIO_DOES_NOT_INVALIDATE_ON`
> states the same limit for the props door as a measured one. Filed as **#15691**. The approved sentence is left as
> approved and marked here rather than rewritten — a dated status note is the record; rewriting an owner-approved
> clause is a new decision.

**The decision state table (`eventKind: decision`).** `status` and `endedAt` decide the
state, and any combination outside this table is **refused at the write door**
(`lifecycle_vocabulary.read_decision_state`) rather than classified:

| name | `endedAt` | `selectedIn` edges | `status` |
|---|---|---|---|
| planned, not opened | absent | — | `draft` |
| open | absent | — | `live` |
| concluded | set | zero or more | `live`, or `superseded` if later replaced |
| called off | set | — | `deprecated` |
| replaced before concluding | set | — | `superseded` |

A decision is **finished** when `endedAt` is set and **concluded** when it is finished and
`live`. Its selection is the `selectedIn` edges it carries — one per selected option, and
possibly none, which is *concluded without choosing*. `deprecated` and `superseded` records
never carry a selection edge. The reads key on those facts, never on the word alone.

An Event endpoint's `status` is also read by `_promote_incident_operators`
(`tortoise/sdk.py`, #7853) as a live/draft gate, so an Ended Event endpoint
suppresses operator promotion exactly as a dead Point does, and a `draft` one
suppresses it as a draft Point does — now by the same vocabulary rather than by a
prop the model disowned.

> **(#2788)** The names this lane historically carried — `name`, `eventStatus`,
> `createdAt` — are props, not projection state, and none of the three is read
> back as Event state. ⚠️ `name` has **no reader left**: its only reader was
> `sdk.backfill_about_entities` (it matched an Event against a Point's content), one of the 26
> dead public SDK methods deleted by `#4282` (2026-10-27, owner ruling) — so nothing in the
> served package performs that match any more. `eventStatus` is an **ingest**
> marker (`scheduled` → `completed`) written by the session/meeting indexers,
> deliberately outside the consistency gate's `status` comparison (which is
> Object / Subject / Event), and the typed commit path cannot set it at all
> (`CommitEvent` is `extra="forbid"`). The `status` key is distinct from those
> three: it is carried by the same extras lane, and it IS read as state by
> `_promote_incident_operators` (#7853) — see the note above. The pack-declared
> fold generalization (#2729) is Object-scoped and does not extend to Events —
> the Event-carries-state question was answered **no** in #2725 and then
> **reversed** in #15147 (§4.5 above). The half-honoured shape this paragraph
> used to describe (#11825: a write accepted while belief honoured it and every
> retrieval leg ignored it) no longer describes the code: the write door enforces
> the vocabulary and the decision table, `_STATUS_FILTERED_LABELS` includes
> `Event`, and the parity gate compares the field. The record of that change is
> the `v3.40` entry in `docs/ONTOLOGY-CHANGELOG.md`; this document states the
> model, which is why the sentence above no longer carries a status.

### §4.6 Source

| Field | Type | Required | ISO/PROV/DC | Meaning |
|-------|------|----------|-------------|---------|
| `url` | string | ✅ | `dc:source` / `pav:retrievedFrom` | Permalink back to original |
| `sourceKind` | string | ✅ | — | Extensible source TYPE vocabulary — **the core list and the pack extension point are in §5** + `source_credibility.SOURCE_KIND_DEFAULTS` are canonical; e.g. github_issue, github_pr, slack_message, linear_card, linear_cycle, document, agentSession, meeting_summary, meeting_transcript, meeting_minutes. Tier-form values (T0-T4) mirror to `credibilityTier` (dual-write, #398). The meeting kinds register **NEUTRAL** (#2726) — the tier question is deliberately left open |
| `credibilityTier` | string | — | — | T0-T4 credibility tier — the property the inheritance adapter reads (v3.2) |
| `contentHash` | string | ✅ | `premis:messageDigest` | **Version anchor** — the digest of the content read. A differing hash on re-fetch is a **new version**, not an edit (see *Versioning* below) |
| `title` | string | — | `dc:title` | Human-readable label. Defaults to url |
| `ingestedAt` | ISO8601 | ✅ | `pav:importedOn` | When Tortoise first saw this source — **Source's spelling of the canonical transaction-time start `createdAt`** (§4.7) |
| `updatedAt` | ISO8601 | — | `dc:modified` | Last version transition. **Journalled since `#5024`:** a hash transition emits `SourceVersioned` carrying `previousContentHash` + the recorded instant, and the fold reads that instant — never the replay clock. Pre-`#5024` the write bumped it in place with no record of its own, so a rebuild re-stamped it (`#5024`) |
| `validFrom` / `validTo` | ISO8601 | — | `prov:generatedAtTime` / `prov:invalidatedAtTime` | **The CURRENT version's valid-time window** — when the content held in the world (declared §4.7, #3642). **`validFrom` is written since #3644**: `_upsert_source` sets it to the version's OBSERVATION instant (the same instant `create_source` mints for `updatedAt`, one clock read, carried on the record) through the same hash-diff gate as `version`/`updatedAt` — a create, a stub completion, or a real transition, never a no-op re-check. A version has no content-side date of its own (a version *is* "the content as read at an instant"), which is why the observation instant is definitional here and not the borrowed write clock §4.1/#3654 forbids for a Point; a caller-asserted start (a known publication date) is a separate additive input, deliberately not accepted yet. Coverage is the `create_source`/`_upsert_source` path only — a stub minted by `_link_source` writes none, and **absent means an open/unbounded start** (the replay never stamps one: `$vf` is recorded, never `coalesce($vf, $now)`). **Two further `:Source` writers move the version anchor without moving the window** — `_upsert_document` (the `DocumentCreated` fold) and `_materialize_session_source` (the capture path) — so a source this path stamped can be left with a **present-but-stale** start (tracked on **#3644**, pinned by `test_pinned_gap__*`). Since **#5097** the capture writer's metadata DOES replay (a trailing `SourceCreated` that carries the node's `validFrom` verbatim, so a rebuild no longer CLEARS a window); it still never MOVES one. **`validTo` is written as a JOURNAL fact, not a node property**: the node holds the CURRENT version, whose window is open (absent IS the open end — Cypher cannot write NULL), so the prior version's close lives on the `SourceVersioned` record as `previousValidTo`, equal to that record's `validFrom` by construction (§4.6's "closes the old one in the same act"). A `:Source` REMOVAL sets the node's `validTo`; no such path exists yet (#3590 S2). A prior version's window is a journal record — see *Versioning* |
| `expiredAt` | ISO8601 | — | — | Transaction-time expiry — when our record of this version stopped being current (declared §4.7, #3642). Still unwritten: no `:Source` removal path exists, and the removal field's meaning is exactly the decision **#3590** S2 owns (the same one that leaves Point's `expiredAt` unable to distinguish *replaced* from *withdrawn*). A version transition does NOT set it — `validTo`/`previousValidTo` is the window fact |
| `documentKind` | string | — | `bibo:Document` subclasses | **Genre**, when `sourceKind: document` — the core vocabulary is in **§5**. Distinct from `sourceKind` (§4.4) |
| `format` | string | — | `dc:format` | Storage format (markdown, jsonl, yaml, cypher). In `_SOURCE_HANDLED` since D10 — **the model version is v3.15 (§4.4), the code half that moved it is PR #5127** (`#5142`) |
| `externalId` | string | — | `dc:identifier` (external) | System-of-record ID (Slack ts, GitHub issue #) |
| `sourceDate` | ISO8601 | — | `dc:date` | Evidence-age clock for recency decay (falls back to `ingestedAt` — the pipeline-arrival proxy, #398) |
| `provenance_spans` | JSON | — | — | Window spans derived from the capture path's `provenance_refs` (plan-defined, #909 §4.3 #6; written by the capture path, slice 5+) |
| `is_episodic` | bool | — | — | Quota exemption discriminator — true on the session Source (registered #909 §4.3 #13; planned for the capture path, slice 5+) |
| `version` | integer | ✅ | — | **Monotonic version counter**, 1 at creation, +1 on each content-hash change. The cheap ordinal beside `contentHash`'s identity |
| `rawState` / `rawStateAt` | string / ISO8601 | — | — | **The raw-availability axis** — the *third* value on a source record, after identity (`url`) and version (`contentHash`); `STORAGE-ARCHITECTURE.md` §9.4 ③ places it there, not as a fourth kind of source. `rawState` is **recordable** as `present` (the documented way back) or `deleted` — **a deletion is an ACT**, recorded durably and BOUNDED by the deletion-marker TTL (**10 days** — Cassandra's `gc_grace_seconds` default; metadata about the link back to the raw, never a copy of it and never a retention period on user content — **R1**, whose authority is `docs/retention-and-deletion.md`). `rawStateAt` is the instant the state was **recorded** — minted on **every** state-carrying write, including `rawState='present'`; when `rawState` is `deleted`, the marker's expiry policy is derived from it. **`offline` / `access_revoked` are CONDITIONS, observed live and NEVER stored** (#3998 owner ruling, Option A, 2026-10-14): an observation is **caller-supplied** at read time and never persisted, so a read holding no observation reports only the recorded act, and a condition found in stored data is not part of this axis — the availability resolution reads it fail-closed as `unrecognised`. **Read-time contract:** a recorded act WINS over any observation, so a probe can never un-delete a memory; with no observation the read reports the record it holds and always emits the entry (never an empty result standing in for an unreachable raw); expiry authorises a LATER, JOURNALLED drop of the marker and never resurrects on read. The state rides the source write and, on a **version transition**, the **`SourceVersioned`** record; the property is refused on the generic entity surface and via `props` |
| `topics` | array | — | `dc:subject` | Topic list captured from the source |
| `summary` | string | — | `dc:description` | Summary captured from the source |
| `sessionId` | string | — | — | The session this source arrived in |
| `eventId` | string | — | — | The Event that ingested this source — the 1-hop audit hop to the mechanism snapshot (§3.5) |
| `story_arc` | string | — | — | Arc continuation, for a source captured as part of a longer session narrative |
| `sourcePath` | string | — | — | Filesystem path, for locally-ingested sources |
| `needs_extraction` | bool | — | — | Explicit signal that this source is awaiting extraction (`--upgrade-all` discovery) — read **after** `doc_status`'s `captured`/`extracted` arms but **before** the generic retired-value arm, so an explicit `true` is discovered even on a `draft` node, while `captured`/`extracted` outrank it (§4.4). `true` ⇒ pending, `false` ⇒ done, and an **absent** value means "no claim", not "done" (a document Source minted with no signal is selected only by `--upgrade` or by an explicit `--include-unstamped`) |
| `_searchText` | string | — | — | Derived full-text index field (coalesce-on-create, overwrite-on-hash-change) |
| `reliability` | float 0..1 | — | — | DERIVED query-time projection (mean of the modulated Beta prior) — documented cache, never authoritative (v3.2, #398) |
| `reliabilityComponents` | JSON | — | — | Cache metadata: tier, decay, factor, assessment_count, derivation time (#398) |
| `reliability_derived_at` | ISO8601 | — | — | Cache freshness stamp (#398) |

> **⚠️ Document `:Source` scoping — which §4.6 REQUIRED fields a document actually supplies (`#5082`; recorded `#5142`, closed here).** §4.4 says a document is a `:Source`, but a document `:Source` is written by **different paths** from the provenance `:Source` (`_upsert_source`/`create_source`): the `DocumentCreated` fold (`entities.py::_upsert_document`), the `objectType='Document'` event branch (`entities.py::_event_plain_merge`), and the hosted `/v1/sessions` transcript MERGE (`hosted_api.py::_execute_commit_writes`) — **all three** are named at the row below. The `sourceKind` gap this note recorded is **closed**; `contentHash` stays **conditional on the read path**:
>
> | REQUIRED field | on a document `:Source` |
> |---|---|
> | `sourceKind` | ✅ **written since #5082 by every writer that creates a document `:Source`** — each stamps `'document'` **CREATE-ONLY** (`coalesce` writes only when the value is absent — #398's never-overwrite contract; the event branch also **fills a pre-#5082 NULL** on its match arm): the `DocumentCreated` fold (`entities.py::_upsert_document`), the `objectType='Document'` event branch (`entities.py::_event_plain_merge`), and the hosted `/v1/sessions` transcript MERGE (`hosted_api.py::_execute_commit_writes`). A document node therefore carries the **TYPE** axis beside its `documentKind` **GENRE** axis (§4.4 — different questions, neither absorbs the other). The value is the registered §5 term and is **NEUTRAL** in `SOURCE_KIND_DEFAULTS`, so no credibility inheritance moves (#398); it agrees with `_mint_source_stub`'s own non-`session:` default (`projection/edges.py`). `list_sources()` still filters on `documentKind` — a document node is not a *provenance* source |
> | `contentHash` | ⚠️ **written on the path that READS content.** Since PR #5592 (`#5422`, `700960943`) the extraction-ingest path writes it through a preserve/replace gate: an absent or empty (`''`) hash preserves the stored one, an empty stored hash is completed, and a differing hash **replaces it on the SAME node** (never a second `:Source`). The `#900` index path (`_doc_write`) and `--capture-metadata` deliberately emit none (no content read — the latter skips extraction by design), so a document node can sit with `contentHash = NULL` until extraction; the `_required_sweep` harnesses scope the `contentHash` clause to provenance Sources for exactly this reason |
> | `version` | ✅ **written by the same clause**, advancing with the hash exactly as §4.6 specifies ("1 at creation, +1 on each content-hash change"), so the pair §4.6 calls a version anchor can no longer be half-written |
>
> The recorded ruling is **#5013 Q2** (*"KEEP BOTH AXES. A source is `sourceKind: document` **and** carries a genre"*) plus §4.6's REQUIRED marking — the `#5082` write implements it; it is **not** a licence to read §4.4 as *"a document is a `:Source` that carries no `sourceKind`"*, and **not** a licence to close it by collapsing the two nodes (§4.4's `OVERRIDES`).
>
> **What the write does and does not move downstream (`#8525` review).** It does **not** move credibility: a
> document node resolves **no tier** (`SOURCE_KIND_DEFAULTS['document'] is None`), so it contributes no group
> to `_apply_source_inheritance`'s aggregate; and the #398 word-point un-freeze requires a **resolved
> evidence body** (a tiered source, or an ORIGINATING `agentSession` whose weak body is the evidence), so a
> word Point whose only source is a neutral document keeps its authored `set-by-author` baseline instead of
> being re-labelled `inherited-from-source` with nothing inherited — the false provenance report
> (`calibrate_summary` → "inherited from its source's trust rating" for a source with no rating) that the
> un-guarded write produced on the primary path. It **does** change candidate generation, and that is
> intended under **D3** ("registered kinds of any tier count"): `_cross_lens_pool` gates on
> `s.sourceKind IN $registered`, and §5 registers `'document'`, so Points extracted from a document are now
> eligible for the cross-lens candidate pool.

**Versioning.** Identity is `url`; `contentHash` identifies a **version** of that identity. A re-fetched source whose content differs is a **new version, never an edit** — so **identity is stable and version is per-read**, and the two are never conflated.

**The version history is append-only in the journal; the graph shows the current version.** The graph is a *projection* of the journal (§3), so the Source node carries **one** version — the current one — with its `contentHash`, its `version` ordinal, and the **current** version's valid-time window (`validFrom`/`validTo`). A version transition **appends a journal record** that closes the previous version's window and records the new one; it does not rewrite an older graph node, because there is no older graph node to rewrite. **A prior version's window is a journal fact, recoverable by replay** — never a second Source node per `url`.

**What supersedes is the FACTS, not the source.** A version change makes the previously-extracted entities out-of-date; it does not create a Source-to-Source link. The successor facts attach to the standing `:Source` (`extractedFrom` is keyed by `url`, which a version change does not move), and the earlier facts are replaced through the ordinary `CORRECTS` mechanism (§4.7 ‡). **The source is the identity; the entities are the belief.**

**Extraction is version-scoped — the link carries the version read.** Every **Point** derived from a source records **`sourceVersion`** — the `contentHash` of the version it was read from — on its `extractedFrom` link (declared `Point → Source`, §3.3). Currency is then a comparison of that recorded value against the source's current `contentHash`: **a read, never a stored flag** (§4.4), and unanswerable without the version on the link. Derived Events and Objects reach their source through their own links rather than `extractedFrom`, so **the version anchor is a Point-level guarantee** — a class whose provenance does not pass through an `extractedFrom` link is not version-scoped today.

**A Point with several sources is stale when ANY of its links is.** `extractedFrom` is many→many (§3.3), so a Point read from more than one source carries a `sourceVersion` **per link**; the Point is **stale if any** of those links is behind its source's current version, and **current only when every** link is. Partial re-extraction therefore surfaces as staleness rather than passing silently.

**Stale is a read, and `stale` is not `wrong`.** A **Point** is **stale** when its recorded `sourceVersion` differs from its source's current `contentHash` — a **derived predicate**, not a stored status, so nothing can drift. A stale entity **was true of the content that was read** and **remains standing**: supersession is **deferred until the replacement exists**, and when re-inference produces the successor the stale entity is superseded through `CORRECTS`. **Superseded, never deleted** — the previous belief stays queryable alongside the new one. This is the deliberate policy: **a stale belief is strictly better than no belief**, because immediate removal would leave the graph asserting nothing about a subject it previously had a position on.

**A version's window is opened and the prior one closed in the same act (`#3644`).** The version's valid-time start is the instant it was **observed** — `create_source` mints it once, on the same clock as `updatedAt`, and `_upsert_source` writes it only through the hash-diff gate, so a no-op re-check moves neither the node nor the journal. The `SourceVersioned` record carries **both** window facts: `validFrom` (the new version's open, the node's window start) and `previousValidTo` (the prior version's close). The two are the **same instant by construction** — one minted clock under two names, which is what *"closes the previous version's window and records the new one"* means — so the window chain is exactly contiguous rather than "contiguous modulo a fallback". The window is **half-open, `[validFrom, validTo)`**: `previousValidTo == validFrom` therefore places the shared instant in exactly one version — the new one — rather than in both. A `:Source` reader must **not** reuse the Point lane's closed predicate (`_covers`: `validFrom <= t <= validTo`), which would double-cover that instant; no `:Source` reader exists yet, so this is the contract the first one must implement. `previousValidTo` is a **record-only** key: there is one node per `url`, the node holds the current version, and its window is **open** (absent `validTo` is the open end), so the prior version's close can only live in the journal. An absent `validFrom` is an **open start** and is never synthesized at replay time — a legacy record (or a `_link_source` stub, which writes no window) replays to a source with no window, exactly as it was written. **The invariant holds on the `create_source`/`_upsert_source` path only.** Two other `:Source` writers move the version anchor (`contentHash`/`version`) without moving the window, so a source this path stamped can be left with a **present-but-stale** start: `_upsert_document` (the `DocumentCreated` fold, which bumps `contentHash` + `version` on the same hash-diff gate but writes no `validFrom`) and `_materialize_session_source` (the session-capture path, which rewrites `contentHash` without advancing `version` — since **#5097** its METADATA block does replay, through a trailing `SourceCreated` that `_upsert_source` folds as a STUB COMPLETION and that carries the node's `validFrom` verbatim, so a rebuild restores rather than clears the window; what it still does not do is MINT a window or advance `version`, and because the record declares itself a STUB COMPLETION (`_stub_completion`) the fold's hash-diff arm does not advance `version` on replay either — the live write never touches it, so neither does the replay). Extending the gate to them needs a minted instant that is **also replayable** — a clock/mint decision this change does not take — and is tracked on **#3644**; the gap is pinned (never silenced) by `tests/test_source_version_window_3644.py::test_pinned_gap__*`.

**Closing the interval is part of the write.** An unclosed `validTo` reads as *"still true"* indefinitely — the failure mode the whole model exists to prevent — so the journal record that opens a new version closes the old one **in the same act**; it is never a later repair.

**`updatedAt` records the last version transition.** It is not a currency flag — currency is computed from `sourceVersion` against `contentHash`.

**The version record — both halves** (the anchor half is `#5024`, the window half `#3644`). The *version-anchor* half: a hash transition journals a `SourceVersioned` record naming `previousContentHash` and the transition instant, a no-op re-fetch journals **nothing** (`STORAGE-ARCHITECTURE.md` §9.6's cost bound), and a `rebuild_all` replay reproduces the current node field for field. The *window* half (#3644): the same record now carries the version window — `validFrom` (the new version's open, written to the node through the same hash-diff gate) and `previousValidTo` (the prior version's close, a record-only fact) — so closing the prior window is a **recorded act**, and a rebuild reproduces the node's window; the prior window is recoverable from the journal alone. **What remains open** (and is deliberately not claimed): the node's `validTo`/`expiredAt`, which need a `:Source` **removal** path — the field's meaning is **#3590** S2's decision; and a caller-asserted valid-time start (a known publication date), which needs the inversion guards the Point window needed (#3980, #4021, #5358, #5360). The per-field recorded/recomputable split lives in `docs/durability-posture.md` → *`:Source` — recorded vs recomputable, field by field* (R2).

### §4.7 Temporal Model (canonical)

**Every entity answers two orthogonal temporal questions, and supersession is a
third, separate fact. One canonical name per slot (issue #3642).** This section
is authoritative — never infer a temporal slot from a field's spelling.

**Axis 1 — Valid time: "when did this hold in the world?"** The fact's own
window, independent of when Tortoise learned it. Canonical pair:
`validFrom` / `validTo`.

| Slot | Canonical name | Standard | Notes |
|------|----------------|----------|-------|
| start | `validFrom` | `prov:generatedAtTime` | Populated by the date-carrying write paths — the hosted commit path sets it from the payload `when`, mining W-4 from the session frontmatter date (§4.1). An undated session stamps **no** `validFrom` at all (`ConversationMiner._temporal_wire`, #3654), so an **absent** `validFrom` means an **open/unbounded start** (`get_historical_knowledge`) — the write wall clock is never borrowed as a start. **A value that names no instant inherits the same reading** — *no start recorded*, not a lower bound, so the window is unbounded below (see the note under the coverage boundary below): the read path skips an unorderable lower bound, and the write boundary **warns** about such a value and stores it anyway, so a legacy point stays supersedable. `create_point`'s base CREATE map seeds no `validFrom`; caller props — including `validFrom` — are appended to it, so `create_point` itself never **synthesizes** a clock-stamped start either. The `validFrom` → `createdAt` chain is a **render fallback** (`_render_date`), never a create-time stamp |
| end | `validTo` | `prov:invalidatedAtTime` | On **supersession** set to the successor's `validFrom` **when the successor carries one** — the **contiguous Graphiti (Zep) window intent: the old fact stops being true when the new one starts being true** (`supersede_point`, E6 #1538). An **undated** successor (absent `validFrom` ⇒ open start, row above) falls back to its `createdAt`, then to `now` — so the old `validTo` lands on the successor's `createdAt` and the windows **overlap** rather than being exactly contiguous. Exact contiguity requires a successor `validFrom` (`valid_from` kwarg → successor `validFrom` → successor `createdAt` → `now`). The kwarg is a **claim**, not an unconditional override: when the successor carries a stored `validFrom` the two must be **parseable** timestamps naming the **same instant** (compared by instant via `_created_sort_key`, the measure `_covers` uses), else `supersede_point` raises `ValueError` **before any mutation** — a disagreeing kwarg would otherwise gap or overlap the chain (#3980). The kwarg is the sole source for an undated successor **unless it names no instant** — a STRING kwarg that is unparseable falls through to the successor's `createdAt`, and that fallback itself requires an orderable value and otherwise lands on `now` (#5360). **The resolved end is additionally checked against the PREDECESSOR's own `validFrom`**: when BOTH order to an instant and the end is strictly earlier ⇒ `ValueError` before any mutation (#4021), because an inverted window (`validTo < validFrom`) is satisfied by **no** query instant, so the predecessor would be silently unreachable from every read surface — equality (a zero-length predecessor window) remains legal. An **unorderable** bound on either side is NOT compared even so: it names no instant, so a refusal would rest on a lexicographic accident rather than a comparison — the orderability residual is closed on the write path (#5360), except the deliberately-exempt NUMERIC `valid_from` kwarg (whose `str()` form `_covers` still cannot order). `invalidate_point` instead stamps `validTo = now` (no successor ⇒ no contiguity), and refuses with `ValueError` when a stored `validFrom` is after `now` — `retract_point` is the window-agnostic route (#5358) |

> **The coverage boundary is stated here because it was not (#7818).** The read
> path that answers *"what was true at `t`"* (`get_historical_knowledge`'s
> `_covers`, `tortoise/sdk.py`) treats a window `[vF, vT]` as covering `t` iff
> `vF <= t <= vT`, an absent bound read as open — the rule
> `commit_schema.validate_validity_window` declares (#5374), whose agreement test
> pins `t == vT` **and** a zero-length `[t, t]` as covering. Two consequences, both
> stated so they are not rediscovered as defects:
>
> - **A well-formed contiguous chain has ONE shared instant.** For
>   `P[vP, vC] ← C[vC, ∞)` — the shape every dated `supersede_point` writes —
>   `t == vC` is covered by BOTH windows, so `get_historical_knowledge` reports
>   `status="ambiguous"` with two `candidates` there. That is the closed-interval
>   consequence, not corruption and not a silent wrong answer. The instant is also
>   **entry-point-dependent**: entering from `C` reports the two candidates, while
>   entering from `P` — whose CORRECTS walk is backwards-only — resolves to `P`
>   alone. A chain-local tie-break ("prefer the successor") is therefore **not** a
>   route: it makes the answer depend on the id you enter from, the #4021 defect
>   class.
> - **The `validTo` row's prose describes a DIFFERENT (half-open) reading.**
>   *"The old fact stops being true when the new one starts being true"* is
>   `[vF, vT)`; the code is closed `[vF, vT]`. Which is canonical is an **open
>   decision** — flip to half-open (a global boundary-semantics change, which also
>   makes a zero-length window genuinely empty; evaluated as R2 of the #5362 plan),
>   accept the closed ambiguity, or a third shape — tracked at **#7818**. Until it
>   is decided, a shared boundary instant is a known property of the closed
>   reading, not a defect to be silently patched reader-by-reader. The flip is
>   **not a predicate-only change**, and the reason is measured rather
>   than argued. `commit_schema.validate_validity_window` permits
>   `validTo == validFrom` (#5374), so a zero-length `[t, t]` window is already
>   persistable and this closed `_covers` covers exactly one instant: at `t` the
>   read answers `status="found"` with the point as `valid_point` (measured
>   against `get_historical_knowledge`'s `_covers`, which rejects only `vT < t`,
>   and only once `vT` names an instant (#9202 — a bound that names none is not
>   a bound, so it can reject nothing).
>   Under `[vF, vT)` that window covers **no** instant and the
>   same read answers `status="absent"` — the shape of honest absence — while
>   #5361's `malformed` flag stays **silent**, because that detection is strictly
>   inverted (`validTo < validFrom`, `_inverted` returning `kt < kf`, so an
>   equal pair is not inverted) and a zero-length window is not inverted. Both
>   predicates are cited by **symbol**: the line numbers they carried rotted twice
>   (#8337's rename, then #8487's merge into the same file, +291 lines), and a
>   reader cannot tell a rotted line from a current one. So a half-open `_covers`
>   needs the well-formed-**empty** signal
>   R2 names *together with* it, as a reply state of its own; the predicate alone
>   would turn every already-persisted single-instant belief into a claim that was
>   never true at any instant, with no way for a reader to tell.
>
> **A start that names no instant means no start was recorded.** A stored
> `validFrom` that `_created_sort_key` cannot order — an empty value, or text
> that is not an instant — is not a lower bound. The window runs from the
> beginning of time, which is the same answer an absent property gives, and the
> write clock is **never** borrowed as a start. The read path therefore skips the
> lower bound rather than ordering the value: binding it would put such a window
> after every parseable instant, so it would cover **nothing** and a dated query
> would report honest absence for a claim genuinely in force. The write boundary
> **warns** when a caller supplies such a value and stores it anyway — a warning,
> never a refusal, because a legacy point must stay supersedable until its window
> is repaired. Rationale and the ruling behind it: `ONTOLOGY-CHANGELOG.md`.
> Pinned by `tests/test_validity_windows.py`
> (`test_a_start_naming_no_instant_leaves_the_window_open`,
> `test_restore_read_path_treats_falsey_but_present_valid_from_as_present` part b).
> The END agrees on the **gate**, and its **state is settled** (#9202, owner
> ruling 2026-10-25, option B): an unorderable `validTo` bounds nothing —
> `_covers` skips the arm, because ordering a value that names no instant answers
> from a lexicographic comparison rather than from the data, so a probe that
> itself names no instant is covered too (#9202's coverage half, #9408) — **and it
> reports `end_state: "unknown"`**. An end that is stored but names no instant is
> an **un-datable END**: the fact ended, at a time we cannot pin — the same state
> the DECLARED marker (`validToPrecision = "unknown"` with no `validTo`) produces,
> firing the same reply-level `end_state_unknown` / `indeterminate_end_ids` flags,
> so a caller learns the window cannot be excluded rather than that it is still
> true. `END_KNOWN` therefore means **dated**, not **present**, gated by
> `validity.end_state` on the bound's own orderability so that a bound and the
> state reported for it cannot contradict each other; the reading depends on the
> bound, never on how a row spells it. **`END_OPEN` stays reserved for an ABSENT
> end**: an end column carrying a value is an **asserted** end, so "no end was
> recorded" is a claim the record contradicts, and reading it as still-true is the
> fabricated-coverage hazard this vocabulary exists to prevent (#2349/#2350).
> Rationale and the ruling behind it: `ONTOLOGY-CHANGELOG.md`. Pinned by
> `tests/test_validity_windows.py`
> (`test_an_end_naming_no_instant_bounds_no_instant_even_for_an_unparseable_probe`).
>
**Per-end precision and the 3-state end (#2350, E-prec).** The window pair
above carries an **additive** precision layer: `validFromPrecision` /
`validToPrecision` ∈ {`year`, `month`, `day`}, plus the **end-only** marker
`validToPrecision = 'unknown'`. The vocabulary and the ONE validator live in
`tortoise/validity.py`. Precision is metadata about **how precisely the bound is
known** — the stored bound is unchanged, so `_created_sort_key` orders exactly
what it always did — and a legacy bare-ISO bound with no precision property
reads as `day` with **no migration**. The END is **three-valued**: `open`
(`validTo` absent, no precision — still true), `known` (`validTo` present and
**dated**), and `unknown` (the declared `validToPrecision = 'unknown'` with **no**
`validTo`, or a stored `validTo` that names no instant (§4.7); the window
ended but at a time we cannot pin, so **no date is fabricated**). Every
window-consuming read path emits the same `valid_from_precision` /
`valid_to_precision` / `end_state` block through `validity.window_read_fields`,
and a covering candidate whose end is `unknown` also sets `end_state_unknown` on
the reply — so an un-datable end is never read as still-true. `unknown` is
END-only: a window with no datable start is not a window. **A declaration
annotates a bound; it cannot summon one** (#9244) — so both the declared token
and the legacy `day` default sit behind the same orderability gate on a PRESENT
bound, and `supersede_point` inherits the successor's declared START precision
onto the predecessor's END **only when that end came from the successor's own
`validFrom`** (or a `valid_from` kwarg naming the same instant — the write guard
forces equality with the stored start): when the resolution ladder falls through
to `createdAt`/`now` (the start names no instant), the end is stamped with
**no** precision property (#9729).

> **Point's `when` is not a second valid-time slot.** `when` (§4.1) is the
> **occurrence-date input** — the payload-level anchor the hosted commit path
> copies verbatim into `validFrom` on the same node
> (`point_props["validFrom"] = pr.point.when`, in `tortoise/hosted_api.py`).
> It is the same value under the §4.1 spelling, not a second slot — `validFrom` and the payload's occurrence date are **one slot under two spellings**, which is why they grouped together in the field map.

**Axis 2 — Transaction time: "when did our record of it exist?"** The
graph-write clock. Canonical pair: `createdAt` / `expiredAt`.

| Slot | Canonical name | Standard | Notes |
|------|----------------|----------|-------|
| start | `createdAt` | graph-write clock (not a PROV time property) | `ingestedAt` is **Source's** spelling of this slot; `capturedAt` is **Event's** — both are this slot, never a second axis |
| end | `expiredAt` | graph-write clock (not a PROV time property) | When our **record** stopped being current (termination), not *why* it did |

**Event's named alias (deliberate — do NOT rename).** Event spells the
valid-time pair `startedAt` / `endedAt`: for an occurrence, "started/ended" is
the natural reading. It is **the same concept as `validFrom`/`validTo`** — an
explicit alias, mapped to OWL-Time and `prov:startedAtTime` (§12) — not a third
axis. Event's transaction-time start is `capturedAt` (§4.5); Event declares no
transaction-time end.

**Supersession — a third, separate fact.** "When was it replaced?" (implies a
successor) is **not** the expiry axis. `supersededAt` (Object) is its own
concept and **coexists with `expiredAt`** — an Object can be superseded at T1
and expire at T2, so both apply and neither implies the other. Points record
the same fact differently: `status='superseded'` (set by `supersede_point`,
never by `invalidate_point`), **not** `supersededAt`. The `outdated` flag and
the `CORRECTS` edge are shared with `invalidate_point` — they do **not**
identify a supersession on their own, and a reader following them alone
classifies every invalidated Point as superseded (§4.1, §3.1, §5).

**Per-type presence (canonical matrix)** — ✅ implemented · ⚠️ partial · ❌
declared, not built (implementation is tracked separately):

| Slot | Point | Subject | Object | Event | Source |
|------|-------|---------|--------|-------|--------|
| valid start | `validFrom` ⚠️ | `validFrom` ❌ | `validFrom` ❌ | `startedAt` ✅ (alias) | `validFrom` ⚠️ † |
| valid end | `validTo` ✅ | `validTo` ❌ | `validTo` ❌ | `endedAt` ✅ (alias) | `validTo` ⚠️ † |
| txn start | `createdAt` ✅ | `createdAt` ✅ | `createdAt` ✅ | `capturedAt` ⚠️ | `ingestedAt` ✅ |
| txn end | `expiredAt` ✅ | `expiredAt` ❌ | `expiredAt` ❌ | — | `expiredAt` ❌ † |
| supersession | `status='superseded'` ✅ ‡ | — | `supersededAt` ✅ | — | — |

> † **A source's temporal slots are the Source column's.** No `:Object`-labelled write path reaches a Source, so the Object-labelled supersession fold (`_fold_object_superseded` / `apply_supersessions`, which `MATCH`es `(o:Object {id|name})`) **cannot stamp a Source** — **Source supersession is unreachable, not merely unimplemented (`—`).** A content-changing re-fetch is no longer a silent in-place mutation: since `#5024` it journals a `SourceVersioned` record naming the superseded `contentHash`, and since `#3644` that record also carries the **version window** (`validFrom` + `previousValidTo`, the same minted instant) while the node's `validFrom` is written through the same hash-diff gate — so a replay reproduces the node's window and the prior window is recoverable from the journal alone. Both Source window rows are **⚠️, not ✅, for two different reasons**: the valid **start** is written on the `create_source`/`_upsert_source` path only (a `_link_source` stub mints none, and absent ⇒ open/unbounded start; `_upsert_document` and `_materialize_session_source` move the version anchor **without** the window, so a stamped source can carry a present-but-stale start (the capture writer's metadata block has replayed since #5097, but the window half is unchanged) — **#3644**, pinned by `test_pinned_gap__*`), and the valid **end** is a **record-only** fact — the node holds the CURRENT version, whose window is open (absent = open end), so the prior version's `validTo` lives on the record as `previousValidTo` and a node `validTo` would need a `:Source` **removal** path that does not exist yet (**#3590** S2, which also owns `expiredAt`).
>
> **Point valid start is ⚠️, not ✅** — populated by the date-carrying write
> paths only; an undated session (mining W-4) stamps no `validFrom` at all
> (#3654), so an absent `validFrom` is an **open start** and the write wall
> clock is never borrowed as a start. `validFrom` → `createdAt`
> is a *render* fallback (`_render_date`), not a stamp. The open start is why the
> supersession **end** is conditional too: an undated successor contributes its
> `createdAt` (fallback chain above), not a `validFrom`, so its overlap with the
> old window is the open start's consequence — never read contiguity as
> unconditional. This matches the ⚠️ convention `capturedAt` follows; §4.1 marks
> `validFrom` and `validTo` separately.
>
> ‡ **Point supersession discriminator.** `supersede_point` and
> `invalidate_point` write the **same** four markers — `outdated=true`,
> `validTo`, `expiredAt`, and a `CORRECTS` edge. Only `status='superseded'`
> separates them (`supersede_point` sets it; `invalidate_point` never does) —
> §5's status vocabulary and §3.1 encode the same split. The `outdated` +
> `CORRECTS` pair alone classifies every invalidated Point as superseded.

**Cross-Entity Field Map** (non-temporal fields; the matrix above is
authoritative for the temporal slots. Event's transaction-time start is
`capturedAt`; `startedAt` is its occurrence-time start.)

| Field | Point | Subject | Object | Event | Source |
|-------|-------|---------|--------|-------|--------|
| `id` | ✅ | ✅ | ✅ | ✅ eventId | ✅ url |
| kind tag | pointKind | subjectKind | objectKind | eventKind | sourceKind **(+ `documentKind` — the GENRE axis, D10/Q2)** |
| name/title | — | name | name | — | title |
| updatedAt | ✅ | ❌ | ❌ | — | ✅ |
| status | status | ⚠️ SDK extra-prop (projection-owned planned, #2295) | ✅ (fold cache — event-derived) | — | — |
| responsibility | authoredBy | — | edge (§3.5) | — | — |
| ownership | — | — | edge (§3.5) | — | — |
| management | — | — | edge (§3.5) | — | — |
| format | — | — | — | format | **✅ `format` belongs here** — moved into `_SOURCE_HANDLED` by D10 (the model version is v3.15, §4.4; the code half that moved it is PR #5127 — `#5142`) |
| aboutEdges | ✅ | — | ✅ | ✅ | — |
| occurrence date | `when` (→ `validFrom`, §4.7) | — | — | — | — |
| is_episodic | ❌ | — | — | ❌ | ❌ |
| passes_frequency_gate | — | — | ❌ | — | — |

**A value carries no temporal slot of its own.** A stored number's instant is the carrier's valid-time start — `when`/`validFrom` on a `Point`, `startedAt` on an `Event` — never a field of the value. Where a value names no instant, the carrier's absent-start rule applies (§4.7 above) and the write path reports it rather than inventing one; `asOf` was retired for exactly this (#11827).

---

### §4.8 The `:Session` capture container (canonical)

The **`:Session`** node is the capture container: the durable record of one
captured session, holding the capture-attempt outcome and the entity-link
counters, and connecting its turn `Point`s by `CONTAINS`. Unlike the entity
types above, it is **written by many components, each owning a different
property subset** — the two capture lanes, the derived-commit pipeline, the
index-run re-link, the demo seeder, the longmem-eval ingestors, and the journal
folds that re-create the node on replay.

**The machine declaration is `tortoise/session_schema.py`** (`SESSION_PROPERTIES`
/ `SESSION_WRITERS` / `SESSION_PROPERTY_OWNERS`). It is authoritative for the
property set and the owner of each property; this section is its doc mirror,
and `tools/session_retrofit_audit.py inventory` re-runs the writer predicate
over the **tracked tree** (`git ls-files`) — minus the path prefixes and
third-party/cache directories `PREDICATE` declares out of scope — and fails on
drift in either direction (a new writer, or a declared one the predicate no longer finds). The
scan scope is part of that declared predicate, not a private allow-list inside
the tool. The per-property owners below **mirror that
declaration** and are pinned against it by `tests/test_session_schema_3554.py`
(an owner cell that disagrees with `SESSION_PROPERTY_OWNERS` fails the test); a
property with no owning writer is an import-time assertion failure, never a
silently-empty cell.

| Property | Owning writers (`<module>::<function/constant>`) |
|----------|--------------------------------------------------|
| `id` | `_rebuild_all_replay` |
| `created_at` | `_write_session_and_turns`, `_execute_commit_writes`, `_commit_region`, `_seed_demo_graph`, `merge_capture_session`, `ingest_haystack`, `_write_v2_phase_a`, `_fold_session_recorded`, `_rebuild_all_replay` |
| `turn_count` | `_write_session_and_turns`, `_seed_demo_graph`, `merge_capture_session`, `ingest_haystack`, `_write_v2_phase_a`, `_fold_session_recorded`, `_rebuild_all_replay` |
| `turn_max_index` | `_write_session_and_turns`, `_fold_session_recorded`, `_rebuild_all_replay` |
| `is_episodic` | `_write_session_and_turns`, `_link_session`, `_fold_session_recorded`, `_execute_commit_writes`, `_commit_region`, `BACKFILL_STATEMENTS`, `merge_capture_session`, `ingest_haystack`, `_write_v2_phase_a`, `_rebuild_all_replay` |
| `harness` | `_write_session_and_turns`, `_fold_session_recorded`, `_rebuild_all_replay` |
| `capture_lane` | `_write_session_and_turns`, `_fold_session_recorded`, `_rebuild_all_replay` |
| `actor_user_id` | `_write_session_and_turns`, `_fold_session_recorded`, `_rebuild_all_replay` |
| `machine_id` | `_write_session_and_turns`, `_rebuild_all_replay` |
| `model` | `_write_session_and_turns`, `_rebuild_all_replay` |
| `client_captured_at` | `_write_session_and_turns`, `_fold_session_recorded`, `_rebuild_all_replay` |
| `client_captured_at_source` | `_write_session_and_turns`, `_fold_session_recorded`, `_rebuild_all_replay` |
| `source` | `_write_session_and_turns`, `_fold_session_recorded`, `_rebuild_all_replay` |
| `capture_redactions` | `_TURN_WRITE_CYPHER`, `_SESSION_REDACTIONS_CYPHER`, `_fold_session_recorded`, `merge_capture_session`, `_rebuild_all_replay` |
| `capture_ok` | `_capture_abandoned_marker`, `_report_capture`, `_rebuild_all_replay`, `_fold_session_recorded`, `_stamp_capture_attempt_state` |
| `capture_extractor` | `_capture_abandoned_marker`, `_report_capture`, `_rebuild_all_replay`, `_fold_session_recorded`, `_stamp_capture_attempt_state` |
| `capture_extraction_phase` | `_capture_abandoned_marker`, `_clear_capture_phase`, `_rebuild_all_replay`, `_report_capture`, `_write_capture_phase` |
| `capture_extraction_phase_at` | `_capture_abandoned_marker`, `_clear_capture_phase`, `_rebuild_all_replay`, `_report_capture`, `_write_capture_phase` |
| `capture_diagnostics` | `_report_capture`, `_stamp_capture_attempt_state`, `_fold_session_recorded`, `_rebuild_all_replay` |
| `entity_links_attempted` | `_link_off_loop`, `_stamp_entity_link_counters`, `_relink_sessions_after_index`, `_fold_session_recorded`, `_rebuild_all_replay` |
| `entity_links_created` | `_link_off_loop`, `_stamp_entity_link_counters`, `_relink_sessions_after_index`, `_fold_session_recorded`, `_rebuild_all_replay` |
| `value_nodes_created` | `_execute_commit_writes`, `_rebuild_all_replay` |
| `value_nodes_held` | `_commit_region`, `_rebuild_all_replay` |
| `draft_count` | `_execute_commit_writes`, `_rebuild_all_replay` |
| `commit_count` | `_execute_commit_writes`, `_rebuild_all_replay` |
| `updated_at` | `_execute_commit_writes`, `_commit_region`, `_rebuild_all_replay` |
| `lme_question_id` | `ingest_haystack`, `_write_v2_phase_a`, `_rebuild_all_replay` |
| `lme_session_index` | `ingest_haystack`, `_write_v2_phase_a`, `_rebuild_all_replay` |
| `lme_source_session_id` | `ingest_haystack`, `_write_v2_phase_a`, `_rebuild_all_replay` |

**Who is an owner in this table.** A writer owns a property when it carries a
`SET <alias>.<prop>` clause for it. A property used only as a `MERGE` key is **not** attributed
— so the `id` row names `rebuild_all` (whose `SET s += $props` restores the whole
schema) and not the ten writers whose `MERGE (s:Session {id: …})` mints the key.
`id` is the Session's identity key, minted by every writer above; the cell records
who *sets* it.

**The one write primitive.** Every capture lane funnels through
`tortoise/sdk.py::_write_session_and_turns` (#3551) plus the one turn store
`_TURN_WRITE_CYPHER` (#3086); the hosted `POST /v1/sessions` handler holds no copy of the MERGE text and adds only
its own **outcome** counters — as does `TortoiseSDK._capture_session` (the private
door #4282 left in place of the retired public name; see the canonical
*Removed from the surface* record in
`docs/product/canonical-sdk-methods.md`). `rebuild_all` is the one writer whose property set IS
the whole schema (`SET s += $props` over the pre-wipe snapshot), declared as
such rather than enumerated.

#### D9 retrofit — the recorded honest gaps

The #3554 retrofit audit (`tortoise/session_schema.py::audit_session_retrofit`,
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

Each verdict's `where_recorded` field in `RETROFIT_VERDICTS` points at this
section and at the `#3554 amendment` in
`docs/plans/2026-08-25-1714-memory-capture-onboarding.md`.

---

## §5. Core Kind Vocabulary

### Point Kind Vocabulary (core)

```text
statement    # the LOGIC layer — THE extraction write kind (state-centric, option B 2026-08-12)
decision, vision, strategy, plan, goal, target, observation, hypothesis, humanApproval, event   # LEGACY write kinds (write-compat only)
```

> **State-centric alignment (2026-08-12, option B):** Points are the LOGIC layer
> only, and the logic is one kind: **`statement`** — the asserted belief.
> `hypothesis` is FOLDED INTO CONFIDENCE semantics (a conjecture is a
> low-confidence statement); `observation` is removed (anything can be called
> one). `decision`/`humanApproval` are TIMELINE kinds → Event nodes (eventKind
> `decision`/`humanApproval`); `vision`/`strategy`/`plan`/`goal`/`target` are
> STATE kinds → Object kinds (commitment-state family, below); `event` is
> removed (issue #1013 — episodic records are Event nodes with eventKind
> `occurrence`/`turn`). The legacy kinds remain valid write kinds for
> compatibility; extraction emits `statement` only.
>
> **The point↔object and point↔event kind overlap is CORRECT, not compatibility
> residue (#7813 owner ruling, implemented by #7853).** Four kinds sit in BOTH
> the point and object sets — `goal`, `plan`, `strategy`, `target` — and
> `decision` and `humanApproval` sit in both the point and event sets. Under
> the ruling this is the
> model: **confidence (EP) propagates across `:Point`, `:Subject`, `:Object` and
> `:Event`**, so a belief written as an Object or Event is genuinely epistemic
> and must propagate. Do NOT "clean up" the overlap as legacy — it is the
> layer split being unwound (objects ARE in the epistemic layer). The
> *operator* node itself stays `:Point {is_operator:true}`; only its children
> and targets may be any of the four labels. The departure from the pre-#7813
> "write-only" rule is marked at §8 (`OVERRIDES`). The `:Subject`/`:Object`
> operator endpoints are live (`#7902`); the write path admits all four (§3.1).
>
> **Sanctioned gloss — "claim" (#4369).** Where **"claim"** names a belief node, it is a
> **logic-layer Point** — the asserted belief (the logic layer's canonical kind is
> `pointKind: statement`; the legacy write kinds remain valid Point kinds for write-compat,
> above). "Claim" is the sanctioned plain-English gloss for that node, used where "Point"
> would read as internal jargon to a customer; per option A a belief-node use of the noun is
> correct in canonical prose too, and the machine vocabulary is unchanged
> (Point / `statement`).
> **It is not a distinct kind:** there is no `claim` type and no `claim` pointKind, and
> `claim` is never a **canonical** node write value — the SDK's kind vocabulary is
> deliberately open (an unrecognized kind is accepted with a warning), so this is a
> vocabulary rule, not an enforced write rejection. Word-carrying identifiers are untouched —
> the EP slot `claim_id` (§3) and the pack-manifest `storeAs: claim` stream bucket are not
> node kinds; the bucket is a manifest label.

### Object Kind Vocabulary (core)

```text
Project, WorkItem, Problem, tag, user, skill, tool, workflow, agreement, standard, other,
strategy, plan, goal, target,   # commitment-state family (state-centric, 2026-08-12) — states that
                                # commitments produce; carry lifecycle + derived confidence
indicator                       # a measured quantity — a DEFINITION: it names what is measured
                                # (unit, source, cadence, owner) and carries NO pass/fail. A
                                # reading is a separate append-only `:Event`; the verdict belongs to
                                # the derived state, never to the definition. GENERAL, not
                                # dev-scoped — a domain pack's metric family is a SUBCLASS of it
                                # (`dev:doraMetric`), never a second kind for the same concept.
                                # `metric` is not a kind: metric ≡ indicator.
outcome                         # the REALISED end state — what actually changed, and why
                                # (#15642, owner ruling 2026-12-09). Genus: a state. Differentia:
                                # the one the work PRODUCED, so it is not a `goal` (the INTENDED
                                # end — it exists before the outcome does), not an `indicator`
                                # (the MEASURE — a definition), and not a reading of an indicator
                                # (one measurement: a number, not a change). You can move an
                                # indicator WITHOUT an outcome, which is why business
                                # architecture keeps the word.
```

> **Legacy extraction path (pinned, #2727):** the Phase-2 entity stage in
> `tortoise/extractor.py` (`_OBJECT_KIND_VOCAB`) intentionally supports a
> narrower 13-kind subset only — it omits the four commitment-state kinds
> (`strategy`/`plan`/`goal`/`target`), which are extraction surfaces of
> `extractor_v2.CORE_OBJECT_KEYS` (state-centric); `_intersect_object_kinds`
> drops them from the prompt vocabulary and `_normalize_object_kind` collapses
> any that still appear to `other`. The test
> `test_legacy_extractor_vocab_is_a_documented_subset` pins exactly that gap.
> **`indicator` and `outcome` are IN that 13-kind subset, not in the omission set** — the legacy
> vocabulary carries it, so the pinned omission set stays exactly the four
> commitment-state kinds. A core Object kind added later belongs in this subset
> too, or it silently widens the documented gap.
> **Problem family (2026-08-31):** `Problem` = a deviation between actual and desired
> state (anchored in a core `standard`, SLO/target, or declared need). The problem-family
> parent: packs subclass it (dev:`bug` — code deviates from expected behavior,
> dev:`incident` — a service deviates from its SLO/standard, product-strategy:
> `customerProblem` — an unmet customer need) and `risk` is its potential form — a dev
> `risk` POINT (claim) that a problem may occur; when the problem materializes, the
> claim point is superseded/deprecated and the materialized `bug`/`incident` Object
> carries the state (Point supersession is Point→Point; Object creation is separate).
> **State-centric alignment (2026-08-12):** `strategy`/`plan`/`goal`/`target`
> are STATE objects (superseded when a new commitment lands — the old strategy
> is deprecated, the new one promoted). **The four `product-strategy`
> option/state kinds — `useCase`, `userJourney`, `jobToBeDone`, `valueProposition`
> — are objectKinds, declared by the pack** (they are pack kinds, so they are
> not listed in this block: expansion-pack kinds live in `packs/*/manifest.yaml`,
> §9). They are states the business **has** and moves through a lifecycle, not
> beliefs: they carry an Object `status` and derived confidence (§11), never an
> `ep_alpha`/`ep_beta` of their own.
>
> **Goal state (`goalState`) — achievement is a SEPARATE axis (#7856).** The
> commitment-state kinds (`goal`/`target`/`strategy`/`plan`) carry two
> orthogonal fields. `status` is the claim **lifecycle** (draft/live/…, §4.1) —
> whether the node is promoted for use. `goalState` is the goal's
> **achievement** state — a CLOSED vocabulary validated at the SDK write
> boundary (`GOAL_STATE_VALUES` in `sdk.py`): `met`, `active`, `blocked`, `unmet`,
> `superseded` and `abandoned`.
>
> **Status note (2026-11-17, owner-approved — #11824):** `guideline` was
> **removed** from `goalState`. The owner's #6792 form ruling is **not
> withdrawn**; it is reassigned — whether a goal is directional with no
> pass/fail is a question about **priority**, not achievement, and priority has
> no design yet. So `<10 min of CI` is still a legitimate commitment to make; it
> is simply no longer expressed as a `goalState` word. The two must not be conflated: a goal that reads
> `status='met'` is a lifecycle violation, and `goalState` is never
> `draft`/`live`. Because a **draft Point that is only ever a TARGET is
> EP-inert** (wiring promotes only the SOURCE, #131) while `converged=True` is
> still reported, a `goal`-kind **Point** created without an explicit status is
> **born live** (issue #7856) — a goal that can never influence a verdict must
> not be creatable by default. The canonical representation of a goal remains
> an **Object**; the born-live rule is the legacy-Point-leg safety net.

### Event Kind Vocabulary (core)

```text
meeting, decision, experiment, deployment, review, friction, extraction,
documentCreated, roleCreated, pointAdded, sessionCaptured, AgentSession, humanApproval,  # #531
milestone,          # #2767: a milestone is REACHED at a moment — core event (a
                    # `pm:milestone` objectKind declaration was the deformation)
occurrence, turn    # state-centric (2026-08-12): occurrence = generic extracted occurrence;
                    # turn = capture turn records (replaces pointKind 'event', issue #1013)
```

> **State-centric alignment (2026-08-12):** eventKind `decision` is the
> TIMELINE record of a commitment (the resolution is expressed as lifecycle
> writes on the state objects); `occurrence` covers extracted happenings;
> `turn` covers capture turn records. The Episodic layer is the truth for
> lifecycle: Object status is a fold cache over its event stream — never authoritative on its own (§2).
>
> **`decision` is a LIFECYCLE-BEARING event — the process, not the instant of
> choosing.** A deliberation opens, is worked, and closes; the record exists
> before the work does. It carries `startedAt`/`endedAt`, its **menu** as
> `consideredIn` edges and its **selection** as `selectedIn` edges, and its
> `status` word is one of the four lifecycle words (§5 Point Status Vocabulary):
> `draft` (planned, not opened), `live` (open, or concluded), `deprecated`
> (called off), `superseded` (replaced by a later decision). **The table of legal
> `(endedAt, status)` combinations is the authority, and any other combination is
> refused at the write door rather than classified**:
>
> | the decision is… | `endedAt` | `selectedIn` edges | word |
> |---|---|---|---|
> | planned, not opened | absent | — | `draft` |
> | open | absent | — | `live` |
> | concluded | set | zero or more | `live`, or `superseded` once replaced |
> | called off | set | — | `deprecated` |
> | replaced before it concluded | set | — | `superseded` |
>
> **not finished** = `endedAt` absent; **finished** = `endedAt` set; **concluded** =
> finished and `live`. The word cannot tell a concluded decision from an open one — both
> read `live`. What was chosen is not a field at all: it is the `selectedIn` edges, so a
> decision that ratified several options and one that ratified none are both ordinary.
>
> **A decision's options are ordinary entities, never a kind** (see §2's rule that reasons never hang off the decision):
> an option is whatever entity plays that role, and a candidate that does not
> exist yet is a `draft` entity. The role the entity played **in this decision**
> — weighed, selected, passed over — is per-decision and is never a global flag
> on the entity; `live` never implies "selected here". Design and its reasoning:
> `docs/plans/2026-12-03-decision-process-and-options.md`.
>
> **#909 §4.3 #1:** `AgentSession` (EXACT code spelling — capital A; sdk.py `ingest_corpus`/session_indexer.py) is the canonical kind for session-capture Events; `sessionCaptured` (the core kind written by the regex capture path) is an **alias of the same concept** — both remain valid kinds, **no migration**.

### Document Kind Vocabulary — the GENRE axis (core)

> This is a **`documentKind`** vocabulary — the **GENRE** of a document, applied to a `:Source` whose `sourceKind` is `document`. It is **not** an Object subclass vocabulary, and it is **not** the same axis as `sourceKind`.

```text
research, reflectPostmortem, strategyDoc, visionDoc, planDoc, decisionDoc,
meetingNotes, experimentResults, evidenceLog, handoff, transcript, roadmap, brief
```

### Subject Kind Vocabulary (core)

```text
organization, team, role, legalPerson, naturalPerson, agent, other
```

> **`agent` is an ACTOR, not a mechanism (#15707, owner ruling 2026-12-09).** An `agent` Subject is the
> non-human identity whose assertions can be attributed (`authoredBy → Subject`) — a software/AI agent,
> aligned with W3C PROV-O `prov:SoftwareAgent`. The **harness or tool that ran** is still an `Object`
> (`tool`): the mechanism, not the asserting identity. Anonymous assertions leave `authoredBy` absent —
> no synthetic "unknown agent" Subject is ever minted.
>
> **Account layer vs in-graph Subjects (#2311):** the `organization` / `team` kinds above (and their §6 subclasses) are **in-graph Subjects inside a memory** — semantically distinct from the control-plane account unit that owns the graph(s), the **organization account** (billing/tenure; legacy code/API/DB identifiers still read "team"). Subject kinds are not renamed by #2311. Definitions note: docs/registry-graph-schema.md ("Definitions — account layer vs in-graph Subjects").

### Source Type Vocabulary (`sourceKind`) + Credibility Tier

**The canonical `sourceKind` values** — what kind of source this is. The vocabulary is extensible: **core values are here**, pack kinds are declared in the pack manifests (§9) and registered at load time.

```text
conversation, document, agentSession,
github_issue, github_pr, slack_message, linear_card, linear_cycle
```

**Credibility tiers** — a *different* axis, carried on `credibilityTier`:

```text
T0 (meta-analysis), T1 (peer-reviewed), T2 (expert), T3 (anecdotal), T4 (unverified)
```

> **v3.2 (#398):** `sourceKind` is the extensible source TYPE vocabulary — pack-declared kinds (github_issue, github_pr, linear_card, linear_cycle, slack_message, document, meeting_transcript, meeting_minutes...) resolve to a tier ONLY via explicit registration (`register_source_kind_default`) or an explicit `credibilityTier` assignment; **unknown kinds stay neutral** (no inheritance). Connector kinds register explicitly neutral in `SOURCE_KIND_DEFAULTS` (`source_credibility.py`) — connector Source materialization (#388) therefore never alters EP inheritance. The T0–T4 tier semantics above live on `credibilityTier`. The Beta-prior mapping (T0=(10,1), T1=(5,1), T2=(3,1), T3=(2,1), T4=(1.1,1)) is the validated model (docs/ep-source-credibility-experiment.md §1.1).
>
> **Expansion-pack kinds live in the packs, not here.** Pack-declared kinds (dev:epic, product-strategy:product, etc.) are defined in their pack manifests (§9) and registered at load time via the pack registry. This file documents only the core vocabulary; it is not the home for pack kinds.
>
> **(#2726) Meeting-capture kinds:** `meeting_transcript` (raw, first-hand) and
> `meeting_minutes` (structured, mediated) are registered source kinds as of
> v3.16, both **NEUTRAL** (`None`) — operational captures sit outside the
> research-evidence ladder, so they inherit no tier. The tier question (whether
> a raw transcript warrants a first-hand tier and minutes a mediated one) is
> deliberately deferred to #398's mechanism; `register_source_kind_default`
> makes the eventual choice a one-line, reversible registration. Pack manifests
> may declare both in `extraction.sourceTypes` (the validator unions the registry).
>
> **#909 §4.3 #6:** `sourceKind: agentSession` is a registered source-type VALUE (the four-node capture model's session Source — the provenance bridge — carries it; the value belongs to the `sourceKind` vocabulary above, alongside github_issue/slack_message/linear_card/…). Credibility-tier inheritance is keyed on **sourceKind** (#398): the tier resolves via the kind's registered tier default (`register_source_kind_default`) or an explicit `credibilityTier` assignment; unregistered kinds stay neutral (no inheritance).

### Response-Contract Vocabulary (W4 why-layer, #2101 / epic #2080 DM-12)

Additive response-contract labels — NOT new entity kinds. Registered so the
W4 why-block assembly and the S6 contract test share one vocabulary (vocabulary
drift is prevented by the S15 schema-correctness review).

```text
dig_deeper kinds   supports | nand | superseded | tradeoff     # dig_deeper[k].kind (deterministic labels, never LLM prose)
dig_deeper labels  read supports · read the counterargument (NAND)
                   · see what changed · weigh the alternatives  # derived from kind + target verb phrases (UXD 4)
why-block sections why · conflicts · supersession · tradeoffs · dig_deeper · warnings   # enriched-item additive keys (W4 why-layer spec §3.1.1/§6.1)
conflict severity  high | medium | null                         # deterministic from the counter-claim's persisted EP mean
                                                               # high ⟺ mean ≥ 0.6 (repo high-confidence bar); else medium
                                                               # null ⟺ the counter-claim has NO persisted belief (#11702): there is
                                                               # nothing to grade, so it sorts AFTER every graded severity instead of
                                                               # taking `medium` on a fabricated neutral 0.5
tradeoffs[].ep_weight  float | null                            # the alternative's persisted belief mean, or null when it has NO
                                                               # persisted belief (#11702 — never the 0.5 the `coalesce(…, 1.0)`
                                                               # default produced). The ONE precedence every surface shares
                                                               # (`n.confidence` mirror first, then the persisted α/β mean), so this
                                                               # value always equals the `ep` block's `confidence_mean` for the same
                                                               # alternative. `null` sorts a tradeoff AFTER every weighed
                                                               # alternative, and `mitigation`/`operator_id` may be null beside it
degraded_reason    timeout | assembly_error | breaker_open      # degradations only; clean empty = null + empty arrays (W4 why-layer spec §3.1.3)
```

### Point Status Vocabulary (canonical, #432/#690)

| Status | Kind | Transitions to | Notes |
|--------|------|----------------|-------|
| `draft` | initial (opt-in, #1088) | `live`, `deprecated`, `superseded` | Inert for EP computation; promoted by `promote_point` / `update_point(status='live')`, and — for its OWN minted ids — by the capture ingest pass. An AUTHOR-explicit draft on a folded/pre-existing point is never retro-promoted (#1088). A no-status `create_point` is `live`, so draft must be asked for |
| `live` | active | `deprecated`, `superseded` | Full EP participation |
| `deprecated` | terminal | *(none)* | **Ended, and nothing replaced it.** `archived` is accepted on write as a synonym and stored as this word (#11824) |
| `superseded` | terminal | *(none)* | **Ended because something replaced it** — the successor is named. Structural replacement via the CORRECTS edge + **restatement-scoped edge disposition** (semantic edges are triaged per edge, not bulk-transferred); `supersede_point` also sets the legacy `outdated` flag |

> **`retracted`, `outdated` and `archived` are read-side legacy**, not statuses: **in this model** no verb produces them, while every reader still treats them as ended over stored rows (#12855). ⚠️ The code is not yet aligned: `retract_point` **still writes `retracted` today** — a stated residual of #11824, not a description of the model. The `outdated` boolean likewise remains a second, flag-based dead marker (#2498) that readers — including EP's currency predicate — must continue to honour.
>
> **`challenged` is NOT a state** — it is a DERIVED condition emerging from the presence of a NAND operator edge on a live point, queryable as such:
>
> ```cypher
> MATCH (p:Point {status:'live'})<-[:NAND]-(:Point {is_operator:true}) RETURN p
> ```
>
> **Tombstone contract:** Retracted points stay in the graph (`get_point` returns them with `status='retracted'`). Default query surfaces (`query`, `paginated_query`) exclude them; pass `include_retracted=True` or an explicit `status='retracted'` filter to surface them. Deletion via `delete_point` hard-deletes (no tombstone).
>
> **A terminal claim's temporal record is immutable.** Once a claim reaches a terminal status, its valid-time window (`validFrom`, `validTo`, and their precision markers), its transaction-time expiry (`expiredAt`), and its occurrence anchor (`when`) no longer change. Content and metadata stay revisable: a revision is a newer assertion of the same identity, not a restatement of when the claim held.
>
> **Consequence:** a stored inverted window (`validTo` before `validFrom`) on a terminal claim cannot be corrected — it is reported, not repaired.
>
> **Parity decision (#690, amended #1088):** SDK + EventAPI + CLI share a single status vocabulary (`POINT_STATUS_VALUES` in `sdk.py`). A no-status `create_point` is `live` and an explicit `draft` is honoured and never auto-promoted; EventAPI births `draft` as its own journal-composer posture — deliberately NOT SDK parity since #1088; CLI backfill promotes NULL-status legacy points to `live` (migration-only, not a drift). The `:GraphEvent` label is RESERVED for the #432 change-log stream (`{seq, ts, type, payload, event_id}`, zero relationships — graph islands) — distinct from the `:Event` ontology entity with `eventId` (§3.4). See docs/event-catalog.md.

---

## §6. Subclass Model

Packs declare subclasses of core kinds via manifest `subclassOf`:

```yaml
objectKinds:
  - epic
  - issue
subclassOf:
  epic: Project
  issue: WorkItem
```

At query time, `expand_kind("Project")` returns `["Project", "dev:epic"]`. Queries filter by `pointKind IN [...expanded...]`.

**Core subclasses (no pack needed):**

| Parent | Core subclasses |
|--------|-----------------|
| Object | Project, WorkItem, Problem, tag, user, skill, tool, workflow, agreement, standard, other, strategy, plan, goal, target, indicator, outcome |
| Document | **Not a subclass** — a document is a `:Source` (§4.4). Its vocabulary is the `documentKind` genre axis over `sourceKind: document` (§5) |
| Subject | organization, team, role, legalPerson, naturalPerson, agent |

> No Object subclass has its own metadata table — they inherit Object fields verbatim. A document's fields are a source's fields, and they are in **§4.6**.

---

## §7. Equivalence Model

Packs declare equivalences between kinds across packs via `equivalentTo`:

```yaml
equivalentTo:
  issue: [pm:issue]
```

Bidirectional: querying `dev:issue` also returns `pm:issue`, and vice versa.

---

## §8. Semantic-Epistemic Edge Model

A relationship operates on **three layers** — **mechanism + direction** (how it acts, and which way
it runs), **semantics** (the meaning vocabulary), and **predicate + tags** (the specific verb, plus
optional free data). It carries an operator **only when it needs one**.

### The three epistemic mechanisms — support, attack, coherence

Every epistemic relation between two beliefs is exactly one of three mechanisms. The set is
**closed**, and a pair carries **at most one**.

| mechanism | asserts | behaviour | one-way | two-way |
|---|---|---|---|---|
| **support** | this is evidence for that | raises the other where it sits above it, and **lowers it where it sits below** (difference coupling — the one documented case where a SUPPORT edge lowers a belief, see below) | A is evidence for B | each is evidence for the other |
| **attack** | this counts against that | lowers the other, **never raises it** | A counts against B | mutually exclusive |
| **coherence** | A is a necessary condition for B | an unmet condition propagates **loss** to the dependent; a met one never raises either side | A is necessary for B (A falls ⇒ B falls) | both directions of necessity, priced in the stated order |

`IMPL` and `NAND` are the first two. **Coherence is the third**, and it is what a necessity
meaning (`dependsOn`, `hasPart`) is asking for. Both are still written as `IMPL` on the
operator-less direct-edge leg, because a bare edge carries its mechanism as its EDGE TYPE and
there are two (`IMPL`, `NAND`); coherence is reachable there as an **operator**
(`create_operator(op_type="coherence")`, which is what extraction mints). Teaching the bare-edge
leg to carry it is the open follow-up on #12067.

⛔ **Coherence is not "they move together".** Moving together is indistinguishable from support
and is what the old prose said: on `phi_coherence` the dependent never rises because of this
factor — only a necessary condition failing drags it down, which is the directed asymmetry that
makes the third mechanism worth having.

⛔ **Support can lower, and that is not a bug.** `phi_impl` couples the two beliefs by their
difference, so a source sitting BELOW its target pulls the target down. The direction flag decides
WHO receives a message, never the sign of the transfer, so "support only raises" was never true of
the shipped potential — it is recorded here rather than restated as an acceptance property
(`test_support_LOWERS_when_the_source_sits_BELOW_the_target` pins it).

**Direction is the only flag:** it says how far an assertion reaches, not what it means. Two-way
attack *is* mutual exclusivity; for coherence it selects which input is the necessary condition
(`->` = first, `<-` = second).

**Why closed.** Support and coherence agree while everything rises and diverge elsewhere: mutual
support inflates a well-evidenced pair (two reports of ONE fact are not two pieces of evidence),
coherence does not. Both on one pair silently over-states confidence, and the over-statement is
invisible because it looks like strong support. The set is closed so that state is unwritable:
`create_operator` and `create_direct_edge` each refuse a MIXED pair — an operator beside a bare edge of
the other mechanism, in either write order — through one shared reader, over live AND draft operators
(a draft is promoted, and the promotion re-checks nothing).

⛔ **The residual, stated rather than implied:** two BARE edges of different types on one pair
(`:IMPL` beside `:NAND`) are still writable. They do NOT share a message slot — a slot is keyed to an
actual edge (`(src, tgt, rel_type)`), so every shape here occupies its own — and the cost of leaving
them writable is the SAME one the refusal above exists to prevent: two factors pricing one pair with
different functional forms, i.e. an over-statement that looks like strong support. They are retained
only because refusing them changes a shape the engine has always allowed, so this table does not
claim they are refused and does not claim they are harmless. That shape needs the operator-less
`relation` route: a connection that carries `operator` writes an OPERATOR on every route, and an
operator that shares a **PRICED PAIR** with any existing mechanism — bare or operator — is refused,
including through `ingest`, whose Phase 1 reports the refusal as a `violations` entry instead of
raising mid-bundle (#12067). "Priced pair" is the unit the FACTOR prices, not the endpoint set
(`TortoiseEP._factor_pairs`, read by `sdk._priced_pairs`): `IMPL` is a STAR — `inputs[0]` → every
other input — so its TARGETS never price each other, and an n-ary `IMPL` does not conflict with a
mechanism on a pair BETWEEN two of its targets. A `NAND` or `coherence` whose direction flows both
ways prices a clique, so there the two units coincide. Not
covered here at all: `EventAPI.add_operator` (which accepts `IMPL`/`NAND` only, so the third
mechanism is unreachable there) and the projection's own edge fold (`#10306`).

### Reification rule — when an edge gets an operator

**An edge carries an operator iff it needs mitigation, or is an epistemic
support/contradict between epistemic nodes (any of `:Point`, `:Subject`,
`:Object`, `:Event` — see §5 on the point↔object/point↔event overlap; #7813/#7853).**
The operator node itself is always a `:Point {is_operator:true}`; its
children/targets may carry any of the four labels. All other edges stay plain
and carry confidence as an edge attribute.

> **OVERRIDES:** the pre-#7813 "Point→Event operators are write-only in v1, no
> EP propagation" rule — #7813 rules that confidence propagates across
> `:Point`/`:Subject`/`:Object`/`:Event`, so an Event target is epistemic and
> propagates.

| Edge | Operator? | Confidence |
|---|---|---|
| Support / contradict (IMPL/NAND) between epistemic nodes (:Point/:Subject/:Object/:Event) | **Yes** | EP over the IMPL/NAND edge |
| Any edge needing mitigation (+/− relevance) | **Yes** — mitigations attach to the operator | EP over IMPL/NAND |
| Structural edge without mitigation (about\*, performs/produces/uses, memberOf/ownedBy, provenance) | **No** — plain edge | confidence edge attribute |
| `related` — the neutral association edge (§3.9) | **No** — plain edge | **none** — evidence-free by construction; no belief path may read it |

- **Neutral vs structural (#5025):** the `Structural edge without mitigation` row above
  permits a `confidence` attribute on a plain structural edge; for `related` that
  attribute is **not a weight** — the property may exist, and no confidence path reads
  it — because its neutrality is the point. "Structural" and "belief-free" are not
  synonyms:
  `extractedFrom` is structural and **does** carry weight, via the Beta prior set in
  `_apply_source_inheritance`. A predicate is neutral only when no read path traverses it
  — §3.9 records the breach that left `related`'s neutrality a target rather than a fact,
  closed by **#5566** (the affected-set traversal is now `IMPL`/`NAND`-filtered **and**
  directed, so only operator inputs are admitted).

- **Operator-less propagation:** an IMPL/NAND edge may be direct between any two plain epistemic
  nodes (`:Point`/`:Subject`/`:Object`/`:Event` — #7902; no operator); EP propagates over it the
  same way.
- **Direction:** four values, **recorded on the write**: `->` (source → target), `<-` (target →
  source), `<->` (both ways), `-` (none). Lives on the operator node when present, else on the
  edge. EP reads the operator node first, falls back to the edge.
- **Direction comes from semantics.** Each semantics value carries a direction, and the authoring
  path resolves and records it — a caller supplies the meaning and need not state a direction. The
  recorded direction is authoritative. *(Model: `create_operator` / `tortoise_create_operator`
  accept `semantics` and record the meaning's model direction verbatim, recording the basis on the
  operator as `direction_basis` — `explicit` / `semantics` / `default` (#7852 W1). The four-value
  vocabulary is stored and interpreted on every path — `create_direct_edge`, the ingest contract,
  EP and the analyze BFS; the legacy `bidirectional` / `unidirectional` tokens remain
  accepted and readable aliases.)*
- `-` means the connection exists and **no confidence transfers along it**.
- **Lazy promotion:** a plain edge gains an operator only when mitigation
  becomes needed.
- **EP:** for operator-less edges, EP reads direction from the edge and
  initializes the edge message directly (operator-mediated edges compute
  messages on operator update).

Operator-mediated case (support/contradict, with mitigation anchor):

```text
Semantic:   (Feature) ──[addresses]──→ (CustomerNeed)    ← operator.label
Epistemic:        ↑ IMPL, confidence: 0.85               ← EP propagation
Operator:      (op-123)                                   ← mitigation anchor
```

| Layer | Where | What |
|-------|-------|------|
| **Mechanism + direction** | operator (`IMPL`/`NAND`/`coherence`) + the recorded direction | How it acts, and which way it runs: `->` `<-` `<->` `-` |
| **Semantics** | `semantics` field | The meaning: `addresses`, `supports`, `mutuallySupportive`, `mutuallyExclusive`, `refutes`, `causes`, `produces`, `hasPart`, `dependsOn`, `transacts`, `related`, `ownedBy`, `managedBy`, `realises`, `serves`, `access` (the last three added by #15642, owner ruling 2026-12-09) |
| **Predicate + tags** | `operator.label` | The specific verb: `fixes`, `implements`, `deploysTo`, `bearsOn`… plus an optional free tag/note |
| Epistemic | IMPL/NAND edges | Confidence via EP (0-1 continuum) |
| Operator | Point (is_operator:true) | Mitigation target |

### The semantics vocabulary (Layer 2)

**Core is canonical, and a pack aligns to it.** The vocabulary is closed: a declaration outside it
is a typo, not a new meaning, and validation warns, naming the valid alternatives. The value is chosen
by the **co-variance test** — *does the relationship make the two ends' confidence move together?* —
and the answer is the direction the relation records.

| Semantics | Mechanism | Direction | Meaning |
|-----------|-----------|-----------|---------|
| `addresses` | IMPL | `->` | Aimed at / applies to — scope. A one-way link carries weak confidence: a pull request existing that addresses a bug is weak evidence the bug is real. |
| `supports` | IMPL | `->` | Positive evidence, one way |
| `refutes` | NAND | `->` | Negative evidence, one way — the directed attack: the attacker's truth penalizes the target, with no back-pressure (#753) |
| `mutuallySupportive` | IMPL | `<->` | Each end reinforces the other |
| `mutuallyExclusive` | NAND | `<->` | They rule each other out — a mutual restatement |
| `hasPart` | IMPL | `<->` | Composition — the whole REQUIRES its parts, so a part failing should lower the whole and a part being present must not inflate it. ⛔ The mechanism column says `IMPL` because that is the mechanism this table's map DECLARES and the bare-edge leg WRITES, and a bare edge carries its mechanism as its edge TYPE (`IMPL`/`NAND` only). The mechanism that prices necessity is `coherence` and it exists as an OPERATOR (`op_type="coherence"`); carrying it on a bare edge is the #12067 follow-up. ⚠️ Do not pair `semantics="hasPart"` with a `coherence` operator and expect silence: the #9963 disclosure compares the write against THIS map and will (correctly, about the map) report the mismatch |
| `causes` | IMPL | `->` | *A brought B about* — **untyped, any kind to any kind, no restriction.** ⛔ Not the same assertion as `produces` (next row) and not its replacement: W3C PROV states that generation does **not** assert a general causal relation. `causes` is the Layer-3-preferred spelling for a happening → the artifact it created, aligned to `schema:result` / `prov:wasGeneratedBy` (§3.8's structural Event→Object `produces` is a separate layer and does not conflict) |
| `produces` | IMPL | `<-` | **Production, entity → entity** — *the TARGET brought the source into existence.* Direction `<-` because the declared edge is `asset → program` while production runs producer → product, so `->` would assert the asset caused the program. Restored as a Layer-2 meaning by #11083 (owner 2026-11-05, cites `#7848`'s `OVERRIDES:`); the pre-#11083 mapping onto `causes` changed the meaning **and** inverted the direction. ⛔ Not a rename of `causes`: a produced thing may be unrelated to the producer causally, and a cause need not produce anything. |
| `dependsOn` | IMPL | `->` | **PREREQUISITE** — *the target must EXIST, or must have HAPPENED, for this to work* ("the deploy cannot run until the build passes"). ⛔ **NARROWED by #15642 (owner ruling 2026-12-09): this is not a generic "needs".** The build does not **serve** the deploy and the deploy does not **access** the build — it **requires** it; provision is `serves` and use is `access`. One way: the dependent falls when the prerequisite is absent and is **not** raised by its presence, which is what `coherence` prices. ⛔ This map declares `IMPL` for the same reason the `hasPart` row does (bare-edge carriage), and the same caveat about pairing the meaning with a `coherence` operator applies (#12067) |
| `transacts` | — | `-` | A trade or exchange — association only; no confidence either way |
| `related` | — | `-` | The deliberately ambiguous generic association, kept rare. **OVERRIDES:** the common practice of typing every association — a deliberate owner ruling, not an accident; no belief path reads it |
| `ownedBy` / `managedBy` | — | `->` | The core structural rows (§3.6) a pack may name as a relation's meaning. ⚠️ `ownedBy`'s `->` is only the DEFAULT: with its target left open (Subject **or** Object) a declaration carries the sense per edge — see §3.6 |
| `realises` | — | `->` | **Realisation** — a concrete thing → the capability/requirement it EMBODIES ("this feature realises that capability"). `->` is the thing → the capability. ⛔ Not `produces` (that makes the target an output) and not `addresses` (too weak — "aimed at", not "embodies"): the capability OUTLIVES the thing that implements it. Added by #15642, owner ruling 2026-12-09 |
| `serves` | — | `->` | **Provision, ACTIVE → ACTIVE** — one doer PROVIDES something to another ("the ops team serves the billing process"). ⛔ **DIRECTION IS PINNED: the edge is `provider -> consumer`, one edge.** The consumer's dependency is IMPLIED and never written — *"Y serves X"* and *"X dependsOn Y"* are the SAME fact, so `dependsOn` must not be used as the inverse spelling; `relation_write.plan_relation_edges` refuses a stated `dependsOn` that is the inverse of a stated `serves` over one pair. Added by #15642, owner ruling 2026-12-09 |
| `access` | — | `->` | **Use, ACTIVE → PASSIVE** — one doer READS or WRITES a thing ("the reconciler reads the ledger"), **and REQUIRES a qualifier**: `read` / `write` / `read-write` (`pack_registry.RELATION_QUALIFIER_VALUES`, validated by `validate_relation_qualifier`). The qualifier IS the point — it is the information `dependsOn` silently lost, and a read is a different fact from a write on the same pair. ⛔ An unqualified `access` is REFUSED, not written with a default: it would be an unqualified "uses", i.e. `dependsOn` under another name. **Where it is writable, and where it is refused:** the structural mint has no property slot (§9.6), so the generic edge doors carry no qualifier and **REFUSE `access` outright** (`pack_registry.bare_edge_refusal`): `link_entities` (SDK/MCP), `tortoise_create_edge`, and the two onboarding seed surfaces (`hosted_api._OrgSeedSurface.create_edge`, `onboarding.selfhost._SdkSeedSurface.create_edge`); the qualified write is the **relation RECORD** (extraction/narrative), whose `qualifier` is validated before the edge is planned, and pack declarations are validated at load. Added by #15642, owner ruling 2026-12-09 |

**The three #15642 relations are STRUCTURAL** — they say what a connection IS, not which way belief
moves — so their Mechanism cell is `—` for the same reason `related`/`transacts`/`ownedBy`/`managedBy`
are. That is a decision, not an omission: `realises`/`serves`/`access` describe the operating model
(who does what for whom), and pricing them as evidence would make an org chart move beliefs.

> **The `access` qualifier vocabulary is CLOSED (#15642).** `read`, `write`, `read-write`. It is a
> second axis BESIDE the meaning and is not merged into the predicate spelling: `readsLedger` and
> `writesLedger` are Layer-3 verbs riding one meaning, and the meaning keeps the queryable fact.
> A qualifier on a meaning that takes none is REFUSED rather than stored as decoration.
>
> **Direction rule — one fact, one edge (#15642).** `"X dependsOn Y"` and `"Y serves X"` state the
> same reality from opposite ends. Once both spellings exist, writing both counts the fact twice in
> retrieval AND in belief propagation. So: **`serves` records provider → consumer; one edge. The
> consumer's dependency is implied, never written.**

#### The #15642 amendments — owner ruling, 2026-12-09

Four decisions, recorded here because this document is the rulings source (they are implemented in
`pack_registry.py` / `relation_write.py`, not merely described):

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

**Not adopted, for the record:** `constraint` (ArchiMate — the standard that invented it — deleted it
in 2026, folding it into `requirement`, and our ontology already splits it correctly: the limit is a
`requirement` Object, the instrument behind it a `standard`/`agreement` Object), `principle` (stays
under `rule`), `stakeholder` (a `:Subject` plus concern statements, linked by `addresses`), `driver`,
`value`, `meaning`, `assessment`. Evidence: `#14936` (`docs/evidence/14936/`).

**A word that fails the layer test is a LABEL, not a meaning** — #2766's rule, which #11083 applies. `funds` is the worked example: nothing in the machine changes behaviour because a relation is a funding relation, so it stays a **Layer-3 predicate** riding on an existing meaning, and it is deliberately **not** in this table (#7848's correction of 2026-11-08 withdrew the earlier promotion). The movement of money is an **event** (`venture:disbursement`), not an edge.

**Same semantics + different predicates is correct.** `fixes`, `implements` and `deploysTo` all
carry `addresses`; the **predicate** (Layer 3) keeps them distinct. Semantics is a **meaning**
vocabulary, not a shape flag — `addresses` and `supports` are different meanings that share a
direction and are not merged into one word.

> **Direction is recorded on the write — four values: `->`, `<-`, `<->`, `-`.** It comes from the
> connection's semantics and the recorded value is authoritative. `-` means the connection exists and
> **no confidence transfers along it**, so direction and confidence-transfer are one axis. *(The
> legacy `bidirectional` / `unidirectional` tokens remain accepted and readable aliases.)*

A relation declaration may also carry **`nearMisses`** — the sibling predicates or semantics it is
confused with, mirroring `kindDefs`. Each target resolves to a declared predicate or a semantics
value.

### Pack Relation Declarations

```yaml
relations:
  - predicate: decomposesInto
    mechanism: IMPL
    semantics: hasPart
    fromKind: dev:epic
    toKind: dev:issue
    nearMisses: [related]
```

#### The goal-measurement spine (`measuredBy` / `hasTarget`) — declared, never free text

A goal's measurement surface is three core kinds and two **declared** predicates. The kinds are
`goal`, `indicator` (§5) and `target`; the predicates are declared as pack relation declarations,
because a predicate that is only prose is a label a lane invents — and this model has already
paid for one of those (§3.9's `measures`).

```yaml
relations:
  - predicate: measuredBy
    mechanism: IMPL
    semantics: addresses
    fromKind: core:goal
    toKind: core:indicator
    cardinality: many_to_many
    nearMisses: [related, targets]
  - predicate: hasTarget          # the goal the target serves
    mechanism: IMPL
    semantics: addresses
    fromKind: core:goal
    toKind: core:target
    cardinality: one_to_many
    nearMisses: [related, targets]
  - predicate: hasTarget          # the indicator the target is measured against
    mechanism: IMPL
    semantics: addresses
    fromKind: core:indicator
    toKind: core:target
    cardinality: one_to_many
    nearMisses: [related, targets]
```

⛔ **Never `measures`** — §3.9 records it as a name invented when a declared predicate could not
be found — and **never `targets`** — `product-strategy` already declares it for product →
customerSegment, so reusing it here would give one word two meanings.

**A target is linked to BOTH its goal and its indicator**, which is why `hasTarget` carries two
rows. One indicator can feed more than one target and some indicators have none (SRE's *"one SLI
can feed more than one SLO … two marks on the same ruler"*), so the indicator row is `one_to_many`
and nothing requires a target to exist.

**`mechanism: IMPL` is the declaration's CARRIAGE, not a claim that a reading moves a goal's
belief.** A pack relation with `fromKind`/`toKind` must name `IMPL` or `NAND`
(`pack_registry._validate`), so the mechanism here is the `op_type` a caller would pass to
`create_operator` — exactly the `ownedBy` precedent (§8's `ownedBy` row declares no mechanism of
its own, and the relation resolves to its structural path). What moves a goal's belief is the
**derived judgement** (§6: a `statement` Point, `claimClass: 'derived'`, wired `IMPL` into the
goal), and the reading→indicator edge needs no new predicate at all —
`(Event)-[:aboutObject]->(Object)` already exists. **A reading therefore reaches a goal through
the judgement, never through these definitional links.**

**`semantics: addresses` — why an IMPL meaning at all.** `addresses` is §8's weakest IMPL row
(*"aimed at / applies to — scope. A one-way link carries weak confidence"*), which is the honest
reading: an indicator or target *existing* is weak evidence that the goal is a real commitment,
while a reading carries no belief along the link. This is the same reading `dev` already records
for `dev:epic --addresses--> core:goal`.

**Where the declaration lives, and the residual.** The three rows are declared in
`packs/dev/manifest.yaml` beside the commitment spine, because there is no
`packs/core/manifest.yaml` and `dev` is already the home of the `core:goal` endpoint relations;
`product-strategy` (the pack a non-engineering goal would use) declares `depends_on: [dev]`, so
every deployment that can hold a product goal reaches the predicates. ⚠️ **Stated residual, not
hidden:** a deployment carrying neither `dev` nor a pack that depends on it — `agent-ops` and
`project-management`, both `depends_on: []` — has the core `indicator` kind but not the declared
predicates. Closing that needs a core-relations surface, which does not exist.

---

## §9. Expansion Pack Manifest Format

```yaml
namespace: dev
name: "Development"
version: "0.1.0"
tier: free
ontology:
  extends: core
  objectKinds: [epic, issue, code, bug, incident]
  subclassOf: {epic: Project, issue: WorkItem, bug: Problem, incident: Problem}
  equivalentTo: {issue: [pm:issue]}
  pointKinds: [technicalDebt, risk]
  documentKinds: [architectureDoc, apiSpec]
  kindDefs:                     # extractor prompt material (v3, epic #909)
    epic:
      description: A large body of work decomposed into issues
      nearMisses: [issue]
  relations:
    - predicate: decomposesInto
      mechanism: IMPL
      semantics: hasPart
      fromKind: dev:epic
      toKind: dev:issue
      extractable: true
  chains:                       # business-logic paths (v3)
    - id: epicToCode
      steps: [epic, issue, code]
      enforcement: warn
  memory_granularity: 'Durable: the epic/issue state and the reasoning.
    Ephemeral: sprint mechanics, ticket logistics.'
extraction:                     # extraction activation + enforcement (v3)
  active: true
  sourceTypes: [conversation]
  enforcement:
    default: warn
    kinds:
      incident: retry
```

> `requirement` is declared once, by `product-strategy`, as an **Object** kind
> (`subclassOf: requirement: WorkItem`, #7848 owner ruling) — it is not a dev
> point kind. The epistemic claim about a requirement is a separate Point linked
> to it.

Packs are loaded via the pack registry (`PackRegistry`) at startup; their kinds extend the core vocabulary and are queryable via `expand_kind` / `equivalentTo`. The manifest is **declarative only — no code executes on load**; connector/tool entrypoints are code references that are allowlisted (starter packs) and rejected on hosted tenant uploads (ontology-only v1, epic #1891). Authoring guidance: `docs/EXPANSION_PACKS.md` (behavior) + `packs/_template/manifest.yaml` (machine-checkable schema).

---

## §10. Epistemic Recency Modulation

Evidence aging is **user-configurable with a light default** — NOT blunt time decay. Stable facts stay strong regardless of age. Interacts with sourceKind/credibility tier (T0 direct observation ages differently than T4 speculation). Never auto-deprecates old evidence.

> **Decision log (v3.2, #398 open question):** temporal decay granularity = **deferred**
> (per-field / per-sourceType decay curves NOT shipped). Retained: the validated
> `0.95^years` modulation, T0-exempt, keyed on `sourceDate` else `ingestedAt`, recomputed
> per EP run via provenance-marked inherited baselines (`baseline_source='inherited-from-source'`,
> per-point time gate). Differentiated per-tier aging (§10 "ages differently") is a
> §10-implied follow-up; the extension point is the source-type registry's per-kind
> default/tier slot.

---

## §10.5 Cascading Invalidation (Claims 6–7 of the patent)

When an evidence source's confidence changes, downstream propositions that
depend on it through operator chains are **re-evaluated, not stored-flagged**.
Invalidation is a *derived* cascade — consistent with the ontology's
"Object.status is a cache of the event stream, never authoritative" doctrine (§2, §11):

```text
supersede_point / invalidate_point          (§3.1: mark old outdated:true,
                                            create (new)-[:CORRECTS]->(old))
   → _mark_dirty(affected)                  (sdk.py — dirty roots queued)
   → EP re-propagation                      (ep.py _affected_claims: reverse
                                            BFS through IMPL|NAND, max_hops=2)
   → re-persist confidence to affected      (dream.py runs EP on dirty roots)
   → contested-claim detection at query     (get_contested_claims(variance),
     time                                   ep.py — variance from persisted
                                            α/β; also surfaced per-result as
                                            ep.contested in search, #580)
```

**Terminal posterior vacuity decay (#2490):** every terminalizing write
(retract/supersede/invalidate/assess_source + the rebuild folds) decays the
terminal claim to VACUITY — `confidence=0.5`, posterior `(1,1)` — atomically
with the status/flag write, so an include-terminal surface never shows a
frozen pre-terminal posterior. Decay is UNIFORM across #2421 Case-1
restatement and Case-2 correction (the old claim is terminal either way; the
successor recomputes independently). `ep_alpha`/`ep_beta` are deliberately
retained as prior history — there is NO unsupersede path that recovers the
old claim's posterior, so the retained prior is the SOLE recovery vector.
Every contested computation (annotate_ep_batch, rankers, `get_contested_claims`,
`_review_prune`, why, analyze) excludes terminal claims via the shared
live.py predicate (status ∈ {retracted, superseded, outdated, archived,
deprecated} OR `outdated=true`).

**#2488 merge-blocker:** the rebuild-side fold decay applies to the *supersede*
fold only. The `PointInvalidated` rebuild fold (`_fold_point_invalidated`) ships
with **#2488**, so until it lands an invalidate→rebuild cycle **resurrects the
frozen posterior** (no fold re-applies decay). **#2490** is gated on #2488 and
adds `decay_clause('n')` to `_fold_point_invalidated`'s SET when it lands.

**Design decisions (recorded for the patent filing):**

| Question | Decision |
|----------|----------|
| Ontology concept vs implementation detail? | **Derived behavior**, documented here; no new stored entity |
| Dedicated edge type (DEPENDS_ON)? | **No** — reverse traversal of IMPL/NAND operators is sufficient; a stored DEPENDS_ON edge would duplicate structure and drift |
| Representation of "potentially invalidated"? | **Elevated posterior variance** (v > 0.04 → contested), not a stored `pointStatus` — statuses are `{draft, live, deprecated, superseded}` (§5), with `retracted`/`outdated`/`archived` read-side legacy over stored rows (#12855); `outdated` is set only by an explicit terminalizing write (`supersede_point` / `invalidate_point`), never auto-inferred — it does **not** identify a supersession (§4.7) |
| Terminal claims' posterior after terminalization? | **Decay to vacuity** (0.5, posterior (1,1)) at the terminalizing write + rebuild fold (#2490) — never a frozen pre-terminal posterior; `ep_alpha`/`ep_beta` retained as the sole recovery vector |
| Interaction with CORRECTS? | CORRECTS is the *structural* replacement; cascading invalidation is the *belief-level* consequence — both fire from the same write (`supersede_point` → `_mark_dirty`) |

Direction-aware EP (§3.1, #86) is the prerequisite that makes reverse
traversal well-defined: `_affected_claims` follows the recorded direction
(`->`, `<-`, `<->` or `-`), which the connection's semantics determines.*

---

## §11. Reputation (derived, not stored)

`compute_reputation(subject_id)` is a query-time primitive:

```text
subject -[:performs]-> events → outcome operators (Event→Point IMPL/NAND)
  → aggregate success/failure, optionally weighted by recency
  → return reputation score
```

- Not stored (would go stale)
- Bridges procedural history to epistemic belief: "how much weight should this agent's claim carry?"
- **Derived values may be CACHED, never authoritative (v3.2, #398):** Source
  `reliability` is a write-through projection of the query-time derivation
  (recomputed on write events, consistency-checked on read, stamped with
  `reliability_derived_at`) — the derivation is the truth, the cache is a
  performance artifact.

---

## §12. Relationship to Standards

| Standard | Alignment |
|----------|-----------|
| **PROV-O** | Subject→Agent, Event→Activity, Object→Entity. `uses`=prov:used (Activity→Entity, direction-identical), `produces`=prov:wasGeneratedBy inverse, `wasDerivedFrom`=prov:wasDerivedFrom, `performs`=inverse of prov:wasAssociatedWith (PROV names Activity→Agent accountability; we name the Agent→Activity doing verb). **Temporal:** the valid-time window (`validFrom`/`validTo`) ≈ `prov:generatedAtTime`/`prov:invalidatedAtTime` (the entity's existence window); transaction time (`createdAt`/`expiredAt`, Source `ingestedAt`, Event `capturedAt`) is the graph-write clock — a record-reification clock, not a PROV time property. |
| **Schema.org** | Event with startTime/endTime. Action pattern: `performs`=schema:agent inverse (the "direct performer or driver of the action"), `produces`=schema:result, `uses`=schema:instrument (mechanisms) / schema:input. |
| **BIBO** | `documentKind` genre vocabulary (v3.15/D10: an axis over `sourceKind: document`, not an Object subclass). |
| **OWL-Time** | Event is the temporal entity (`startedAt`/`endedAt` = the valid-time alias, §4.7). Non-event validity windows (`validFrom`/`validTo`) are intervals on the same axis. Transaction time is the record clock, not an OWL-Time interval. |
| **Bi-temporal (Graphiti/Zep)** | Two orthogonal axes — **valid time** (`validFrom`/`validTo`) and **transaction time** (`createdAt`/`expiredAt`) — plus supersession as a third, separate fact (`supersededAt` on Object; `status='superseded'` on Point — the `outdated` flag + `CORRECTS` edge are shared with invalidation and do not distinguish the two). Window contiguity on **supersession** is the Graphiti (Zep) **intent, conditional**: `validTo` = the successor's `validFrom` **when it carries one**, else its `createdAt`, else `now` (exact contiguity only for a dated successor); `invalidate_point` instead stamps `validTo = now` (no successor ⇒ no contiguity), and refuses with `ValueError` when a stored `validFrom` is after `now` — `retract_point` is the window-agnostic route (#5358) (§4.7). |
| **RDF-star** | Operators are reified edges with metadata (label + confidence) — RDF-star-like reification for epistemic edges. |
