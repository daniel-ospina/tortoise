---
title: "Tortoise — Canonical Ontology v3.53"
type: data
domain: data
status: live
created: 2026-08-05
updated: 2026-12-26
ownedBy: epistemic-team
aboutSubjects: epistemic-team
aboutObjects: tortoise
doc_status: live
---

# Tortoise — Canonical Ontology v3.53

> **Status:** LIVE — canonical. Co-located with the code it governs (tortoise repo).
> **Supersedes:** ONTOLOGY_v2.5.md (eldato repo, deprecated).
>
> **⭐ This document states the model we WANT — not a status report on what is built.**
> It is the canonical target: the shape the system is being brought to, and a gap
> between it and the code is a **work item**, never a licence to treat the model as
> wrong. **If this document and the code disagree, THIS DOCUMENT IS RIGHT** and the
> code has a defect. The single exception is a *factual* error in the model itself,
> which is corrected here and recorded in `ONTOLOGY-CHANGELOG.md`.
>
> **No issue state, no change history.** New prose here names no PR, no issue and no
> build status **as history**; a reference to *when* something was decided belongs in
> `ONTOLOGY-CHANGELOG.md`, and storage/replay wiring belongs in
> `docs/architecture/STORAGE-ARCHITECTURE.md`. A reference recording **where a term
> or decision lives** is not history and stays.

**Convention:** camelCase throughout. `kind` = classification tag on an entity. `predicate` = named edge between entities. Capture-path/pipeline fields keep their code spelling (snake_case, or a leading-underscore internal field) — e.g. `file_hash`, `is_episodic`, `c_cal`, `provenance_spans`, `_searchText`.

---
CRITICAL RULE: no modification to this file is allowed without explicit approval of the exact changes by Daniel Ospina.

---

## §1. Entity Types

Five core types.

| # | Type | ISO/PROV Mapping | Definition | Label |
|---|------|-------------------|------------|-------|
| 1 | **Subject** | `prov:Agent` / `org:Organization` / `foaf:Person` | Any entity that can act | Who acts |
| 2 | **Object** | `prov:Entity` / `schema:Thing` | Persistent things that exist, are produced, or are acted upon | What persists |
| 3 | **Point** | `prov:Entity` (specialized) | A node in the belief graph — claims, decisions, structural artifacts (the sanctioned user-facing gloss is **"claim"** — §5) | What we believe |
| 4 | **Event** | `prov:Activity` (instantiated) / `schema:Event` | Temporal occurrence — the verb. Reified middle node: (Subject)-[performs]->(Event)-[produces]->(Object) | What happened |
| 5 | **Source** | `prov:Entity` (provenance) / `pav:Source` | Provenance anchor — where content was extracted from | Where it came from |

**Core subclass & SKOS taxonomy model (§4.9, §6):** All entity kinds and document genres live as first-class SKOS `:Concept` nodes grouped into governed `:ConceptScheme`s (`schemeRole: kind`), while domain tags live in topic `:ConceptScheme`s (`schemeRole: topic`). Entities and sources carry `kindConceptId` (`genreConceptId` on documents) paired with `HAS_KIND` (`HAS_GENRE`) edges; packs extend core and pack concepts declaratively via `ontology.concepts` (§9). A **document is not an Object subclass** — it is a `:Source` (§4.4); a source's type axis is `sourceKind` and `documentKind` is its genre.

---

## §2. Four-Ontology Model

Each layer answers a different question. All four are live mechanisms.

| Layer | Question | Entity | How it works |
|-------|----------|--------|--------------|
| **Semantic** | Who/what exists? | Subject, Object, Source (**incl. documents**) | Nouns. Standing structural relations (ownedBy, memberOf, hasPart) via plain edges. |
| **Epistemic** | What do we believe and why? | Point, Operator (IMPL/NAND/coherence + label + EP confidence), and the epistemic targets `:Subject`/`:Object`/`:Event` | Operators connect epistemic targets (`:Point`, `:Subject`, `:Object`, `:Event`); the write path admits all four and EP propagates across them (§8). Belief strength = EP confidence. A **relevance modifier** is not a peer operator kind: it is a Point attached to an operator bridge whose bearing it raises or lowers (§3.9). |
| **Episodic** | What happened when? | Event | Verbs. Append-only, timestamped. Reified middle node: (Subject)-[performs]->(Event)-[produces]->(Object). |
| **Procedural** | What is the current state of work? | Event + folded Object status | **`Object.status` is a write-through cache of lifecycle events** — the event stream is the reconstruction source and the property is a performance cache, folded keep-first per Object. A kind that declares a lifecycle OWNS its state: the built-in connector fold does not apply to it (namespace dispatch on `ns:kind`). |

### State-centric model (core hypothesis — the graph stores STATE, not decisions)

The record is three layers, and confidence is derived, never stored on the state:

- **State** — Objects/options carry their lifecycle (promoted/deprecated/superseded; the episodic events are the truth, status is a fold cache over them) and their **confidence**, derived at read time from the attached Points' EP confidence (§11).
- **Points** — the logic: `statement` is the only extraction point kind. Points connect to the state they argue about (`aboutObject`); the `IMPL`/`NAND`/`coherence` **operators** among them move the object's confidence. A **relevance modifier** is not a peer operator kind: it is a Point attached to an operator bridge whose **bearing** it raises or lowers — so effective weight is `w_eff = w × m`, where `m` is a signed modifier whose neutral is exact `1.0` (§3.9).
- **Events** — what happened, for context: occurrences AND the **decision-as-event** (`eventKind: decision`). The graph says *"this state is based on these reasons"* — never *"this decision was made because of these reasons"*. Decisions stay a timeline, never first-class Points.

**`m` reads the relevance modifier's own confidence to raise or lower the link's weight, rather than pushing confidence onto the linked claims directly.** A relevance modifier Point only raises (`> 1.0`) or lowers (`< 1.0`) the link's weight and does not count as one of the link's claim endpoints; its own confidence scales how much of its declared modification applies across `[0, 1]` (`0.0` disproven ⇒ exact neutral `1.0`; `0.5` unargued ⇒ partial effect; higher confidence ⇒ stronger effect up to the declared grade). The modifier Point's prior expresses belief in the reason itself; `m` expresses how much relevance adjustment that belief licenses.

**What the extractor emits is an inventory of LAYERS, not point kinds:** `statement` Points, `:Event` nodes, `:Object` nodes, `:Subject` nodes and `:Source` nodes (a document is a `:Source`, §4.4), plus the lifecycle writes on Objects.

### Structural vs Epistemic Edges

| Edge | Type | Confidence | Example |
|------|------|-----------|---------|
| performs / produces / access (alias uses) / authoredBy / ownedBy / memberOf / managedBy | **Structural** (plain) | None (factual) | (:Subject "Daniel")-[performs]->(:Event), (:Object "Customer Profile")-[ownedBy]->(:Subject "Daniel") |
| Any of `:Point`/`:Subject`/`:Object`/`:Event` ↔ same | **Epistemic** (operator) | EP confidence | (Event:deployFailed)-[NAND]->(Point:"deploy succeeded") · (Point:"argument for X")-[IMPL]->(Event:decision-on-X) |

**Principle:** operators connect epistemic targets (any of the four labels); `:Subject`/`:Object` may **also** connect via plain structural edges. Evaluations of subjects (expertise, reliability) are Statements (Points) with EP confidence — not edges; reputation is derived at query time. **`confidence` is EP's OUTPUT, not an input** — EP seeds from its own priors (`ep_alpha`/`ep_beta`) and overwrites `n.confidence` on every run; a caller who writes `confidence` asserts nothing about belief.

---

## §3. Edge Topology

### §3.1 Epistemic ↔ Epistemic (Operators — `:Point`/`:Subject`/`:Object`/`:Event`)

| Predicate | From → To | Direction | Cardinality | Standard alignment | Meaning |
|-----------|-----------|-----------|-------------|--------------------|---------|
| `IMPL` | `:Point`/`:Subject`/`:Object`/`:Event` → same | recorded per write — `->`, `<-`, `<->` or `-` | N-ary | Epistemic (EP confidence) | A supports/implies B. |
| `NAND` | `:Point`/`:Subject`/`:Object`/`:Event` → same | recorded per write — `->`, `<-`, `<->` or `-` | N-ary | Epistemic (EP confidence) | A contradicts B — "A and B can't both be true". `mutuallyExclusive` records `<->`; `refutes` records `->` (the directed attack: the attacker's truth penalises the target, no back-pressure). |
| `coherence` | `:Point`/`:Subject`/`:Object`/`:Event` → same | recorded per write — `->`, `<-`, `<->` or `-` | N-ary | Epistemic (EP confidence) | Necessary condition or mutual dependency (§8). `hasPart` and `dependsOn` route to `coherence` with `<-` (requirement → dependent); `coherence` with `<->` models mutual dependency. |
| `hasPart` | Point → Point | `<-` (composition; requirement → dependent) | N-ary | Structural via `coherence` operator (`hasPart` semantics) | A contains B; routes to `coherence` with `<-` (parts/whole dependency, §8). |
| `CORRECTS` | Point → Point | unidirectional | 1→1 | — | New point **corrects/replaces** an outdated point — the shared structural replacement marker of supersession and invalidation (§4.7 ‡). Marks the target `outdated: true`. |

**Supersession and invalidation share `CORRECTS`.** `supersede_point(old, new)` marks old `outdated:true`, creates `(new)-[:CORRECTS]->(old)`, and disposes of old's edges; `invalidate_point(id, corrected_by)` does the same but transfers no edges, so the old point retains only the CORRECTS edge as provenance. Only `status='superseded'` separates the two.

**Edge disposition is decided per edge at write time** — never silently bulk-transferred. Two cases look alike and demand opposite handling:

- **Restatement** — the new point says the same thing more precisely (better source, fixed typo, merged duplicate). Every connection still applies; edges and belief transfer (belief-preservation is asserted).
- **Substantive correction** — the new point exists *because* a refutation landed. The refuting NAND must **not** re-attach to the successor; belief recomputes structurally with the refutation gone.

Content-independent edges (identity edges such as `aboutObject` when the target is unchanged; merges carry everything) are safe to transfer deterministically. Semantic edges (IMPL/NAND) route to a carry / drop / **pend** triage with the rationale stored per edge; pended edges are non-voting placeholders surfaced only when an answer depends on them. A refutation that motivated a correction never re-attaches; a refutation that still applies is kept.

**Direction** is recorded on the operator Point, or on the edge when no operator is present: `->`, `<-`, `<->`, `-`. It comes from the connection's semantics and the recorded value is authoritative; operators lacking the property read as `<->`, and the legacy tokens `bidirectional`/`unidirectional` remain valid aliases. `-` means the connection exists and no confidence transfers along it.

**The operator label vocabulary is declared, and derived:** a `label` passed to `create_operator` is declared when it is `IMPL`/`NAND`, a value of the §8 Layer-2 semantics vocabulary, or a predicate an installed pack declares (`pack_registry.CORE_OPERATOR_LABELS`). Declaredness is not shape: an undeclared label still warns without blocking (warn-not-block). A **retired** spelling (`opposes`, `holds`, `funds`) is deliberately not declared, so it keeps warning and the caller learns the canonical word.

> **Replay and projection rules for supersession** (the `DirectEdgeRepoint` journal, replay-key resolution, the record's one-hop apply, the cycle residual) are in `docs/architecture/STORAGE-ARCHITECTURE.md` → *Structural-edge transfer and supersede replay*.

**Extraction NAND direction policy:**

- **New-claim-attacks-existing-claim → `->`** (directed): "you now claim ¬D against D" is an attack on an existing belief. This is the common, measured-correct case.
- **Mutual restatement → `<->`**: when both claims are asserted together as mutually exclusive.
- Extraction-emitted NANDs record `->` — extraction asserts something NEW against something EXISTING; `<->` is the rare explicit mutual case.

### §3.2 Point ↔ Entity (Cross — Semantic ↔ Epistemic)

Per-type edges (chosen over a single polymorphic edge — matrix-per-type architecture).

| Predicate | From → To | Direction | Cardinality | Standard alignment | Meaning |
|-----------|-----------|-----------|-------------|--------------------|---------|
| `aboutSubject` | Point/Event → Subject | unidirectional | many→many | `schema:about` (typed) | What Subject this describes. |
| `aboutObject` | Point/Event/**Session** → Object | unidirectional | many→many | `schema:about` (typed) | What Object this describes. |
| `aboutEvent` | Point → Event | unidirectional | many→many | `schema:about` (typed) | What Event this describes. Event is a target only. |
| `aboutPoint` | Event → Point | unidirectional | many→many | `schema:about` (typed) | What Point this Event describes. |
| `tests` | Object (`core:WorkItem` or `core:plan`) or Event (`core:experiment`) → non-operator Point (`core:statement`) | unidirectional (`->`) | many→many | analogous to `lsc:tests` | A work item or plan names the statement it intends to test. An experiment Event names the statement that attempt actually tested, even if the result was inconclusive. |
| `aboutDocument` | Event → **Source** | unidirectional | many→many | `schema:about` (typed) | What document this Event is about. **A distinct predicate from `aboutSource`** — `aboutDocument` is snapshot-derivable and is rebuilt at the old point on replay; `aboutSource` is deliberately excluded and never resurrects. |
| `aboutSource` | Point/Event → Source | unidirectional | many→many | `schema:about` (typed) | What Source this describes (e.g. an evaluation of a source). May coexist with `extractedFrom`. **Not snapshot-derivable by design.** |
| `aboutAction` | Point → Point (legacy) | unidirectional | many→many | `schema:about` (typed) | Legacy predicate retained for historical Action edges (Action is no longer an entity type). No automatic producer. |
| `TAGGED` | Point / Subject / Object / Event / Source → Concept (legacy: Tag) | unidirectional | many→many | `schema:keywords` / `dcterms:subject` | Topic concept link in a `topic`-role `ConceptScheme`. Reads expand downward over `BROADER*` and symmetric `EXACT_MATCH` without traversing upward or across `RELATED`. Legacy `:Tag` nodes remain snapshot-derivable during transition. |
| `HAS_KIND` | Point / Subject / Object / Event / Source → Concept | unidirectional | many→one | `rdf:type` / `dcterms:type` | Links an entity to its type `:Concept` inside a `kind`-role `ConceptScheme`, mirrored by `kindConceptId`. Taxonomy-only and EP-inert. |
| `HAS_GENRE` | Source (`document`) → Concept | unidirectional | many→one | `dcterms:format` / `bibo:Document` | Links a document `:Source` to its genre `:Concept` inside `core:documentGenres`, mirrored by `genreConceptId`. Separate from `HAS_KIND` (`sourceKind`). |
| `BROADER` | Concept → Concept | unidirectional (DAG, acyclic) | many→many | `skos:broader` | Child concept specializes parent concept. Upward inheritance for membership and `behavior` resolution; downward (`narrower*`) ONLY for read filtering. Strictly EP-inert. |
| `RELATED` | Concept ↔ Concept | symmetric | many→many | `skos:related` | Associative semantic link between concepts (e.g., `core:rule` ↔ `core:standard`). Strictly EP-inert and expansion-inert (never widens read filters or inheritance). |
| `EXACT_MATCH` | Concept ↔ Concept | symmetric | many→many | `skos:exactMatch` | Identity equivalence between two concepts across packs or schemes (e.g., `dev:issue` ↔ `pm:issue`). Bidirectional in read filters and membership. Strictly EP-inert. |

> **`about*` endpoint rules:** a `:Source` does not carry `aboutSubject`, `aboutObject`, or `aboutEvent` — what a source's contents are about is carried by the nodes extracted from it. Events do not describe other Events (`aboutEvent` has Event as target only).
>
> **`aboutEvent` is content-only:** the edge means "this Point describes this Event" — never "this Point was produced by this Event". Capture-path provenance lives on the Point's **`eventId` property**, with the chain `(Point)-[:extractedFrom]->(Source)-[:references]->(Event)` (§3.3/§3.4). New writes must not mint provenance `aboutEvent` edges; pre-existing ones remain readable and are semantically reinterpreted (no migration). Subject-resolution fallback via a Point's source event requires the `eventId` property; legacy `aboutEvent`-only points do not resolve that fallback.
>
> **Legacy:** the `aboutEntities` property is superseded by the per-type `about*` edges. `schema:about` is polymorphic; we split per type for graph performance.
>
> **Replay, journaling and writer coverage for these edges** (the `EntityLinked`/`SessionRecorded` journal carriers, the session-linking pass, the `TAGGED` replay split and its live-vs-replay divergence) are in `docs/architecture/STORAGE-ARCHITECTURE.md` → *Point/entity edges: producers, journal carriers and replay*.

### §3.3 Point → Source (Provenance)

| Predicate | From → To | Direction | Cardinality | Standard alignment | Meaning |
|-----------|-----------|-----------|-------------|--------------------|---------|
| `extractedFrom` | Point → Source | unidirectional | many→many | `pav:retrievedFrom` (inverse) | This claim was extracted from this source. One source backs many Points, and **one Point may be backed by several sources** — the edge is written per source, with no upper bound. Its edge properties are in §3.3a. |

### §3.3a Provenance and Operator Edge Properties

Properties carried on provenance/structural edges — and, for `IMPL`/`NAND`/`coherence`, on the operator node (`:Point {is_operator:true}`) when present or on the direct `IMPL`/`NAND` edge when operator-less — stated once here rather than repeated in each predicate row.

| Edge / Carrier | Property | Type | Required | Meaning |
|----------------|----------|------|----------|---------|
| `extractedFrom` (edge) | `sourceVersion` | string (`contentHash`) | ✅ when the source is versioned | The `contentHash` of the version the Point was read from. Currency is this value compared against the source's current `contentHash` — a read, never a stored flag (§4.6). A Point with several sources carries one **per link**; it is stale when ANY link is behind its source. |
| `extractedFrom` (edge) | `quote` | string ≤200 | — | Supporting wording for this specific source link, stored on the `extractedFrom` edge when a Point is backed by multiple Sources whose wording differs from the Point's primary `quote` (§4.1). |
| `IMPL` / `NAND` / `coherence` (operator node, else direct `IMPL`/`NAND` edge) | `direction` | enum: `->`, `<-`, `<->`, `-` | — (defaults `<->`) | How far the assertion reaches — which end receives a message, never the sign of the transfer (§3.1, §8). |
| `IMPL` / `NAND` / `coherence` (operator node, else direct `IMPL`/`NAND` edge) | `label` | string | — | The Layer-3 verb (`fixes`, `implements`, …). Declaredness is the derived union in §3.1. |
| `IMPL` / `NAND` (edge) | `msg_alpha` / `msg_beta`, `back_msg_alpha` / `back_msg_beta` | float | — | Graph-persisted EP warm-start messages (forward and backward slots). Load-bearing graph state, documented in `docs/architecture/STORAGE-ARCHITECTURE.md` → *EP warm-start message cache*. |
| `ownedBy` (edge) | `direction` | enum: `->`, `<-` | — (defaults `->`; per declaration) | `->` = the TARGET owns the source; `<-` = the SOURCE owns the target, read as a stake in it (§3.6). |

### §3.4 Source → Entity (Provenance)

| Predicate | From → To | Direction | Cardinality | Standard alignment | Meaning |
|-----------|-----------|-----------|-------------|--------------------|---------|
| `references` | Source → **Subject/Event/Object/Source** | unidirectional | 1→many | — | The source links to / references this entity. The target may be a Subject, an Event, an Object, or another Source. A document is itself a `:Source`, so it is covered by the Source target. `Subject`, `Object`, and `Event` links are reference links with no `sourceVersion` anchor (version scoping is Point-level, §4.6). Wired in the ingest path: the source a document arrived through is linked to it, and external artifacts referenced in a captured conversation become external Source nodes the session Source `references`. |

`(Point)-[:extractedFrom]->(Source)-[:references]->(Entity)` — layered provenance. A Source carries `sourceKind` (the type vocabulary, §5) and `credibilityTier` (T0-T4, §4.6).

Connector entities (GitHub/Linear/Slack) get Source nodes at the projection choke point: the connector event's metadata materialises `(Source {url})-[:references]->(Event {eventId})`. The gate fires only on a registered connector `sourceKind` or an explicit `sourceUrl` (never on bare `source`); `sourceKind` is set on CREATE only — a pre-existing Source's kind is authoritative (never-overwrite). When no per-entity URL exists, `Source.url` falls back to a container-scope string (`slack:{channel}`, `linear:{team_key}`) — the reference still resolves, coarser than a permalink. Projection details (re-poll idempotency and GitHub `sourceObjectId` wiring) are in `docs/architecture/STORAGE-ARCHITECTURE.md` → *Connector Source materialization*.

### §3.5 Subject → Event → Object (Procedural)

| Predicate | From → To | Direction | Cardinality | Standard alignment | Meaning |
|-----------|-----------|-----------|-------------|--------------------|---------|
| `performs` | Subject → Event | unidirectional | N-ary | **`schema:agent` inverse** (we go Agent→Activity) | X **did** this. |
| `produces` | **any → Object or Point** | unidirectional | 1→many | `schema:result` / `prov:wasGeneratedBy` inverse | Output artifact the source created — an Object, or a decision Point (`humanApproval`, §3.8). Event→artifact is the encouraged pattern, not a restriction. ⚠️ This STRUCTURAL Event→artifact row is a separate layer from the Layer-2 meaning `produces` (§8 records that meaning `<-`, target→source) — the two do not conflict (§8, `causes` row). |
| `uses` (alias of `access(read)`) | Event → Object | unidirectional | N-ary | **`prov:used`** (direction-identical) / `schema:instrument` | Input the event consumed — **including the mechanism** (skill/tool/workflow Object) that produced the output. `uses` is an ALIAS of `access(read)`: writers normalise it to the `access` edge (with implicit `read`), never a separate `:uses` edge. The actor who performed the event is a Subject, not a mechanism Object. |
| `wasDerivedFrom` | Object → Object | unidirectional | N-ary | `prov:wasDerivedFrom` | Entity derivation (distinct from Source provenance). |

> **One edge, two names:** `uses` = `prov:used` (present tense in our vocabulary, past in PROV's); it is stored as the alias target `access(read)` (`(Event)-[:access]->(Object)`), never a second `:uses` edge. `produces` = `schema:result`; `prov:wasGeneratedBy` names the reverse.
>
> **Mechanism provenance ("how was it produced"):** the producing mechanism is a first-class Object linked via `access` (the `uses` alias maps to `access(read)`) — `(Event)-[:access]->(Object {objectKind: skill|tool|workflow})` — so it is searchable and shared. The **agent** that performed the event is the Subject on `performs`, the asserting identity. Mechanism *specifics* (version, model, config, pipeline hash) live in the immutable event-log record, reachable via the Event's `eventId`, and are not materialised as per-event nodes.

### §3.6 Subject ↔ Subject (Organisational)

| Predicate | From → To | Direction | Cardinality | Standard alignment | Meaning |
|-----------|-----------|-----------|-------------|--------------------|---------|
| `participatesIn` | Subject → Event | unidirectional (`->`) | N-ary | `schema:attendee` | Subjects involved in an event, from the event's participant list — falling back to its `subject` when no explicit participants are given. Also promoted to Layer-2 semantics (§8). |
| `authoredBy` | Entity → Subject | unidirectional (`->`) | N-ary | `dc:creator` | Authorship — the target Subject created or authored the source entity or claim (§3.5–§3.6, §8). |
| `memberOf` / `hasMember` *(aligned onto `hasPart`)* | Subject → Subject *(normalised to `group -[:hasPart]-> member`)* | `hasPart` (`<-` coherence / `group -> member`) | N-ary | `org:membership` / `dcterms:hasPart` | Organisational membership in a team/group/organization aligns onto `hasPart` with defined direction (`group -[:hasPart]-> member`): narrative `memberOf` (`member -> group`) reverses endpoints onto `group -[:hasPart]-> member`, and `hasMember` (`group -> member`) normalises directly onto `group -[:hasPart]-> member`. `holdsRole` stays a distinct concept (person→role is not membership). (`memberOf` remains accepted on legacy/onboarding structural surfaces and `hasMember` remains the choice-set structural carrier.) |
| `managedBy` | Entity → Subject | unidirectional | N-ary | RACI Responsible | Operational responsibility. |
| `ownedBy` | Entity → (**Subject \| Object**) | unidirectional (per edge) | N-ary | RACI Accountable | Accountability, data boundary. The target is a Subject or an Object, so the predicate alone cannot say which end owns which — **the per-edge `direction` carries the sense**: `->` = the TARGET owns the source; `<-` = the SOURCE owns the target, read as a stake in it. No code validates endpoint kinds by semantics: the ruling is carried per declaration and reported, not enforced. |

> **OVERRIDES:** prior `ONTOLOGY.md` §3.6 standalone `memberOf` / `hasMember` split — folds organisational membership onto canonical `hasPart` containment/composition with explicit direction (`group -[:hasPart]-> member`) rather than expanding core Layer-2 vocabulary with structural synonyms (Owner Decision 1, 2026-12-16, `#14936`).

### §3.7 Object ↔ Object

| Predicate | From → To | Direction | Cardinality | Standard alignment | Meaning |
|-----------|-----------|-----------|-------------|--------------------|---------|
| `wasDerivedFrom` | Object → Object | unidirectional | N-ary | `prov:wasDerivedFrom` | Derivation. |
| `hasPart` | Object/Subject → Object/Subject | `<-` (whole/group → part/member) | N-ary | `dcterms:hasPart` / `org:hasMember` | Composition and organisational membership (`Whole/Group -[:hasPart]-> Part/Member`). Inverse traversal (`<-[:hasPart]-`) covers "part of" and "member of" — no separate `partOf` edge, and narrative `memberOf`/`hasMember` normalise here (§3.6, §8). |

### §3.8 Event Edges

| Predicate | From → To | Direction | Cardinality | Standard alignment | Meaning |
|-----------|-----------|-----------|-------------|--------------------|---------|
| `performs` (in) | Subject → Event | unidirectional | N-ary | `schema:agent` inverse | Actor — who did it. |
| `produces` | **any → Object or Point** | unidirectional | 1→many | `schema:result` | Output artifact — an Object, or a decision Point (§3.5). |
| `uses` (alias of `access(read)`) | Event → Object | unidirectional | N-ary | `prov:used` | Input consumed; stored as the `access` edge (alias), never a separate `:uses` edge. |
| `nextEvent` | Event → Event | unidirectional | 1→1 | — | Sequencing (Graphiti NextEpisode equivalent). |
| `IMPL`/`NAND` | `:Point`/`:Subject`/`:Object`/`:Event` → same | recorded per write | N-ary | Epistemic | Outcome influence on belief. |

> **The canonical Event→Point pattern (`humanApproval`):** a human approval of a planning artifact is an Event (`eventKind: humanApproval`) plus a decision Point (`pointKind: humanApproval`). The Event carries occurrence provenance (approver `performs`, artifact `access` — the `uses` alias, claim `aboutPoint`, decision `produces`); the decision Point seeds the grounding a-vector and receives an EP evidence prior `Beta(10,1)` so dependent claims strengthen. Fan-out is `-[:IMPL {direction: "unidirectional", label: "approvedBy"}]->` per approved claim — deliberately unidirectional so claim weakness never back-propagates into the approval. No stored `approved` status on Objects: approval is derived from the event stream at query time.

### §3.9 Valid Predicate Vocabulary (code)

All structural edges must use one of (enforced in `_create_edge`):

```text
performs, produces, access, authoredBy, ownedBy, managedBy,
hasMember, holdsRole, memberOf, reportsTo,
participatesIn, hasPart, related, tests, dependsOn, references,
wasDerivedFrom, consideredIn, selectedIn
```

**Vocabulary-only edges** (valid predicates with zero producers): `reportsTo` (org hierarchy), `dependsOn` (pack-declared, used for kind expansion), and `related`. All remain valid for `create_edge()`. `uses` is accepted as an alias of `access(read)` and normalised to `access` on write (#15674).

**`tests`** records one directed link per pair, readable from either end. A run does not inherit its plan’s targets. The link is non-transitive and stays with the statement version tested. Core declares the three pairs in §3.2. Packs inherit them through `BROADER`. Initially only explicit writes are allowed.

**`consideredIn` and `selectedIn` are the two decision predicates, and they are a PAIR.** `(entity)-[:consideredIn]->(:Event)` is the decision's MENU — one edge per option it weighed. `(entity)-[:selectedIn]->(:Event)` is its SELECTION — one edge per option it chose, so zero (concluded without choosing) and several (a pool that ratified more than one) are both ordinary. Both point AT the decision, both are plain edges with no properties, and neither carries a role: the role (`considered` / `selected` / `rejected`) is DERIVED from the two edges plus `endedAt`, never stored. A selection writes the menu edge when it is missing, and recording a selection CONCLUDES the decision, stamping `endedAt` when unset.

**`related` — the neutral association link.** Use it when two things are connected and you mean nothing more than that. Three meanings follow: it has **no direction** ("A related to B" is the same statement as "B related to A"); it **does not chain**; it is **not a hierarchy** (never substitutes for "part of", "member of" or "reports to").

**It carries no epistemic weight, by decision (#5025, owner ruling).** Nothing that computes confidence may read it: it must not be traversed when support is propagated, and it must not be traversed when the system weighs source trust. Its symmetry, non-transitivity and hierarchy-disjointness follow the SKOS Reference, and they are **declared, not machine-enforced** — `create_edge` applies no logic for `related`. On supersession and replay, `related` is neither transferred nor resurrected (absent from both `DERIVABLE_STRUCTURAL_RELS` and `SUPERSEDE_STRUCTURAL_RELS`). Where relevance is expressed, it is on the **operator** (an IMPL/NAND attached to the operator's node), matching the AIF `RA-node` shape — illustrative, not authoritative. Plain support or contradiction between two claims may also be an operator-less direct `IMPL`/`NAND` edge (§8).

**Relevance modifiers** attach only to operators (`(op:Point {is_operator:true})-[:mitigated_by]->(m:Point)`): attaching a relevance modifier to a non-operator violates the ontology, and generic `create_edge` cannot write it.

**Relevance modifier semantics — a signed modifier of an operator's bearing:** `w_eff = w × m`, with baseline **`m = 1.0` exact neutral**, `m < 1` lowering the link's relevance and `m > 1` raising it.

```text
charge='decrease'   slight ×0.80 · moderate ×0.625 · strong ×0.50 · decisive ×0.10
charge='increase'   slight ×1.25 · moderate ×1.60  · strong ×2.00 · decisive — REFUSED
```

- **Geometric symmetry & extremes:** Equal grades are reciprocals in log space (`±0.223 / ±0.470 / ±0.693`). Relevance has a floor (zero bearing) and no ceiling above fully bearing, so `increase × decisive` has no valid cell and is refused at write doors. Undeclared writes default to `decrease × moderate`.
- **Multiplicity & symmetric cancellation:** An operator may carry multiple distinct live relevance modifiers (both increasing and decreasing relevance). Opposing relevance modifiers combine symmetrically in log space so equally strong "more relevant" and "less relevant" arguments cancel cleanly to neutral (`1.0`). Stacking in the same direction is smoothly bounded within `[0.10, 2.00]`.
- **Confidence scaling:** Each relevance modifier's effective adjustment scales smoothly with its own EP confidence across `[0, 1]` (§2). A fresh unsourced relevance modifier Point starts at the universal `50%` neutral default (§5); its declared grade adjusts the operator's weight and is never fused into the modifier Point's own prior.
- **Ordering:** The combined modifier is applied after structural weight derivation and its clamp, then bounded by the modifier-expanded range.

---

## §4. Entity Metadata

> Columns: ISO/PROV/DC = standard alignment. Only the live field set is listed — legacy JSONL-only fields are dropped. The per-field **build record** and historical post-mortems are in `ONTOLOGY-CHANGELOG.md`.

### §4.0 Common Entity Fields

The slots shared across entity types, stated once here instead of repeated per type. Per-type tables below add only type-specific fields or type-specific behaviour.

| Field | Applies to | Required on | Type | Standard | Meaning |
|-------|------------|-------------|------|----------|---------|
| `id` | all | ✅ all (Event: `eventId`; Source: `url`) | string | `dc:identifier` | Canonical identity. A Point prefers a ULID (content-addressed `pt_<sha>` is a sanctioned id form and the commit endpoint's idempotency anchor); Event uses `eventId`; Source uses `url`. |
| `status` | Point, Subject, Object, Event | — | enum | `pav:status` | Closed four-word lifecycle — `draft`, `live`, `deprecated`, `superseded` (§5). Absent reads `live`. `archived` is accepted on write as a synonym of `deprecated` and stored as `deprecated`. |
| `validFrom` / `validTo` | all (Event alias `startedAt`/`endedAt`; Source = current version's window) | — | ISO8601 | `prov:generatedAtTime` / `prov:invalidatedAtTime` | **Valid time** — when the fact held in the world (§4.7). |
| `createdAt` | all (Source: `ingestedAt`; Event: `capturedAt`) | ✅ Point, Subject, Object, Source | ISO8601 | `dc:created` | **Transaction-time start** — the graph-write clock (§4.7). |
| `expiredAt` | Point, Subject, Object, Source *(Event declares none)* | — | ISO8601 | — | **Transaction-time end** — when our record stopped being current (termination), not why (§4.7). |
| `supersededAt` / `supersededBy` | Object, Subject *(Point carries `status='superseded'`)* | — | ISO8601 / string | — | **Supersession** — a third, separate fact: when it was replaced, and by what successor name (§4.7). Absent on non-superseded entities. |
| `updatedAt` | Point, Subject, Object, Source | ✅ Point | ISO8601 | `dc:modified` | Last write; on a Source, the last version transition. |
| `kindConceptId` | Point, Subject, Object, Event, Source | — | string (`cpt_*`) | `dcterms:type` | Resolved SKOS type `:Concept` ID paired with `HAS_KIND`, stored beside the string `<entity>Kind` property for read parity and downward taxonomy expansion (§4.9, §6). |
| `is_episodic` | Point, Event, Source | — | bool | — | Quota-exemption discriminator for episodic records. |
| `goalState` | Point, Object | — | enum | — | A goal's **achievement** state — closed vocabulary `met`, `active`, `blocked`, `unmet`, `superseded`, `abandoned` — validated at the SDK write boundary. A **separate axis** from `status`: `status` says whether the goal is promoted for use, `goalState` says whether it is met. The two endings align with `status` (`abandoned` ↔ `deprecated`, `superseded` ↔ `superseded`); **a write whose ending disagrees with `status` is refused**. `None` clears. Only meaningful on `goal`/`target`/`strategy`/`plan`. |

### §4.1 Point

| Field | Type | Required | ISO/PROV/DC | Meaning |
|-------|------|----------|-------------|---------|
| `content` | string | ✅ | `schema:text` | The claim text. |
| `pointKind` | string | ✅ | — | Classification tag. Extraction writes `statement`; `decision`/`vision`/`strategy`/`plan`/`goal`/`target`/`observation`/`hypothesis`/`humanApproval`/`event` are legacy write kinds (§5) + pack pointKinds. |
| `is_operator` | bool | — | — | true for operator Points. |
| `op_type` | string | — | — | `IMPL` / `NAND` / `coherence` (operator Points only). |
| `confidence` | float 0..1 | — | — | EP posterior mean, computed by propagation. |
| `c_cal` | float 0..1 | — | — | Calibrated confidence — the calibrated counterpart to the EP posterior, written by the calibrated pipeline. |
| `quote` | string ≤200 | — | — | Primary provenance quote — the source text this claim was drawn from (secret-scanned); when a Point is backed by multiple Sources with distinct wording, per-source quotes live on `extractedFrom.quote` (§3.3a). |
| `when` | ISO date ≤40 | — | `prov:atTime` | Occurrence-time anchor — the date a state-change/decision/date-bearing fact is "as of"; `""` = undated; absent on timeless durable beliefs. It is the same slot as `validFrom` under a second spelling (§4.7), never a second valid-time slot. |
| `authoredBy` | SubjectID | — | `dc:creator` | Who created the claim. |
| `lastDreamedAt` | ISO8601 UTC | — | — | Freshness stamp — the last EP write-back that **converged** on this claim. NULL = never dreamed, which ranks STALEST in the stale-first scheduler. Non-operator claims only; written atomically with `confidence`; failed/non-converged runs never update it, and operator-less claims get a trivial stamp via the scan path. Index invariants (`is_operator` is never indexed) are in `docs/architecture/STORAGE-ARCHITECTURE.md` → *Index invariants (`is_operator`)*. |
| `embedding` | vector | — | — | Semantic embedding (FTS + vector search). |
| `speaker` | string | — | — | Role tag on episodic turn Points (user/assistant/…) — written by the one shared turn store, so every capture lane writes it. |

**Values.** A *value* is a number plus a reference, kept as flat sibling properties on the entity that carries it. It carries no confidence, no embedding and no numeric index — it is found by its entity, not by similarity. The reference's standard decides the fields: for **money**, ISO 4217 — `amountMinor` (integer minor units, never a float), `currency` (alpha-3, per amount, **never a graph default**), `minorUnitExponent` (checked against the pinned table), plus `verbatim` (the source text, required only where the value was derived from prose). **Percent has a storing shape** (`basisPoints` int 0–10000, plus `verbatim` only where the value came from prose); ratio, duration and quantity are declared value shapes with no storing implementation yet. **A date is not a value shape** — it is the valid-time slot (§4.7). A value's raw detail may live outside the graph, addressed by `:Source`: the graph records the observation and the crossing, never the series.

- **A value carries no temporal slot of its own.** A stored number's instant is the carrier's valid-time start — `when`/`validFrom` on a Point, `startedAt` on an Event — never a field of the value. Where a value names no instant, the carrier's absent-start rule applies (§4.7) and the write path reports it rather than inventing one.

### §4.2 Subject

| Field | Type | Required | ISO/PROV/DC | Meaning |
|-------|------|----------|-------------|---------|
| `name` | string | ✅ | `foaf:name` / `schema:name` | Human-readable name. |
| `subjectKind` | string | ✅ | `dcterms:type` | The §5 subject-kind vocabulary (`organization`, `team`, `role`, `legalPerson`, `naturalPerson`, `agent`, `other`). |
| `externalIds` | list[{`provider`, `id`, `permanence`}] | — | — | External-identity reconciliation (Entra, Okta, OIDC, GitHub/Slack, temporary session IDs). `permanence` is `permanent` or `temporary`. |

**Subject lifecycle & supersession.** `status`, `supersededBy`, and `supersededAt` (§4.0) are projection-owned on Subject: writes validate `status` against the closed four-word lifecycle vocabulary and refuse undeclared values, supersession records `status='superseded'` together with `supersededBy` (successor name) and `supersededAt` (the fold instant), and default retrieval excludes terminal Subjects.

**Why no `subjectStatus`?** PROV-O, W3C ORG and FOAF model agent existence temporally (`validFrom`/`validTo`) with termination events, not status enumerations. The shared `status` covers "is this team active?" while Events capture the how/why of changes.

> **Registration durability and the write/read guard sets** (the `SubjectAdded` journal probe, supersession replay, terminal-status read set, reserved-name narrowing) are in `docs/architecture/STORAGE-ARCHITECTURE.md` → *Entity registration durability — Subject*.

### §4.3 Object

| Field | Type | Required | ISO/PROV/DC | Meaning |
|-------|------|----------|-------------|---------|
| `name` | string | ✅ | `schema:name` | Human-readable name (`name` aliased over the stored `title`). |
| `objectKind` | string | ✅ | — | The §5 object-kind vocabulary + pack objectKinds. |
| `title` | string | — | `dc:title` | Display title. |
| `status` | string | — | `pav:status` | Write-through cache of lifecycle events (`ObjectRegistered`→`live`; `ObjectSuperseded`→`superseded` + `supersededBy` + `supersededAt`; built-in connector work-item events→`in_progress`/`completed`; pack-declared `kindDefs[].statuses`/`folds` for the pack's own kinds, dispatched on the namespaced kind and suppressed for built-in folds once a kind declares a lifecycle). Core Object types accept `draft`, `live`, `deprecated`, `superseded`; an Object created without a status stores none and reads as `live` (never a fabricated `live` write). `superseded` means replaced and names the successor; `deprecated` is ended with nothing replacing it (`archived` is accepted as its synonym on write and stored as `deprecated`). A journal rebuild still restores a supersession recorded without a successor. `in_progress` and `completed` are **positions, not lifecycle words** — they are stages of the kind's declared pipeline (`pipelineStageId`), and built-in connector folds target those stages. `outdated` and `retracted` are not Object lifecycle words and are not retained. Pack-declared kinds validate against their own declared words, which become their pipeline stages rather than a wider status list. |
| `supersededAt` | ISO8601 | — | — | The fold timestamp written by the supersession fold — a separate fact from `expiredAt`: "replaced by a successor" and "our record stopped being current" are independent and both can apply (§4.7). |
| `supersededBy` | string | — | — | Successor name written by the same fold. A successor that is not visible (never created, excluded, empty) renders a name-only annotation, never a fabricated link. |
| `passes_frequency_gate` | bool | — | — | Frequency-gate result flag — false entities are still written, flagged. |

> **Responsibility fields (authoredBy / ownedBy / managedBy) are EDGES, not node properties** — see §3.5–§3.6.
>
> **Object registration durability** (the `ObjectRegistered` journal probe, `createdAt` synthesis, and the non-durable classes) is in `docs/architecture/STORAGE-ARCHITECTURE.md` → *Entity registration durability — Object*.

### §4.4 Document — a source, not an entity

A document is a **`:Source`** (§4.6). Its bytes live **outside the graph**, reached through the source; the Points, Events and claims **extracted** from it carry the epistemic weight, and `extractedFrom` ties each extracted Point to the source it was read from. A source's fields and versioning rules are in §4.6 — this section states only what is specific to a document.

**A document stays TWO nodes.** The document node (`url = <document id>`) remains **distinct** from the corpus provenance Source (`url = source_url`). The collapse is **deliberately DEFERRED, not done**: merging the two turns the `(corpus Source)-[:references]->(document Source)` edge into a dropped self-loop, and the index-completeness gate's `edge` clause then reports every doc unit incomplete forever. Read *"a document is a `:Source`"* as **a label and a field model**, never as an invitation to merge the two nodes.

> **OVERRIDES:** the common *"one node per source"* default — collapsing a document and its provenance source onto a single node — **the document node and the corpus source stay two `:Source` nodes**, because the collapse drops the `references` edge as a self-loop and leaves every doc unit permanently incomplete for the index-completeness gate. A deliberate, **deferred** decision (#5013, `OVERRIDES:` posted on #5013), not an accident of history.

`link_source_to_entity` writes no `references` edge when a Source target resolves to the same node as the source: the degenerate self-loop is refused at the writer. That guard makes the *edge* safe; it does not merge the two nodes.

**`documentKind` is the genre axis.** When `sourceKind: document`, `documentKind` names the **genre** of the document; the core vocabulary is in §5. `documentKind` is not `sourceKind`: `sourceKind` answers *what kind of source this is*, `documentKind` answers *what genre of document it is* — neither absorbs the other.

**Liveness and currency are reads, not fields.** *"Is this source still good?"* is answered from the entities extracted from it — high confidence, not superseded, not under a `NAND`; the source inherits its health from its contents, so nothing is stored to keep in sync. Whether the extracted Points are *about the current content* is decided by the version recorded on the extraction link against the source's current version (§4.6), never by a flag.

**`doc_status` is retired, and a surviving one is READ.** The write path no longer sets `doc_status`, and extraction completion REMOVEs it. Retiring a field does not delete data already on disk, so both extraction readers honour one they find, in this order: `captured` ⇒ pending (even beside a legacy writer's boilerplate `needs_extraction: false`); `extracted` ⇒ done (even beside a stale `needs_extraction: true`); an explicit `needs_extraction: true` ⇒ pending (read *before* the generic retired-value arm); any other retired value (`draft`) ⇒ pending for `--upgrade` only. With no `doc_status` and no `needs_extraction`, an **absent** value is "no claim", never "done".

**`content` is not a graph property.** A document's bytes live in raw storage (`docs/architecture/STORAGE-ARCHITECTURE.md` → *3. The architecture: the ontology's own split, made physical*); the graph holds the entity that references them, never the text.

> **Meeting capture (target state):** a captured meeting lands as a Document (`documentKind: transcript` for a raw `meeting_transcript` capture; `documentKind: meetingNotes` for structured `meeting_minutes`) whose provenance Source carries the matching `sourceKind`. Both Source kinds register **NEUTRAL** (no credibility inheritance).

### §4.5 Event

| Field | Type | Required | ISO/PROV/DC | Meaning |
|-------|------|----------|-------------|---------|
| `eventId` | ULID / content-addressed | ✅ | `dc:identifier` | Unique occurrence ID — ULID by default; the `AgentSession` Event uses a content-addressed form (hash of session_id + captured_at) as its deterministic MERGE anchor. |
| `eventKind` | string | ✅ | — | The §5 event-kind vocabulary + pack eventKinds. |
| `format` | string | — | `dc:format` | Storage format (jsonl default, markdown). |
| `startedAt` / `endedAt` | ISO8601 | — | `prov:startedAtTime` / `schema:startDate` | Valid-time extent — Event's **named alias** of `validFrom`/`validTo` (§4.7), not a distinct axis. |
| `status` | `draft` \| `live` \| `deprecated` \| `superseded` | — | — | **The lifecycle word — a projection-owned state field.** The same closed four-word vocabulary every knowledge kind carries (§4.0); absent READS `live`. It says whether the RECORD is current — never that the occurrence did not happen — and it is **never the whole state**: `endedAt` decides whether the occurrence ended, and its `selectedIn` edges decide what it chose. |
| `capturedAt` | ISO8601 | — | — | Event's **transaction-time start** (§4.7) — when our record of the occurrence was captured, the bi-temporal complement to `startedAt`/`endedAt`. |
| `started_at` | ISO date ≤40 | — | `prov:startedAtTime` | **Payload-level** valid time on extracted-occurrence events: the extractor emits it from the session-date anchor; the graph property stays `startedAt` (coalesce `started_at → captured_at → now` server-side). |
| `subject` | SubjectID | — | `prov:wasAssociatedWith` (inverse) | Who performed the event (mirrors the `performs` edge). |
| `object_name` / `object_type` | string | — | `prov:used` | What was acted on / produced. |
| `file_hash` | string | — | — | SHA-256 of the file's UTF-8 text content (text-mode, universal newlines — CRLF-immune). |

**An `:Event` carries the lifecycle word like every knowledge kind.** What is specific to an event is its **extent**: `startedAt` and `endedAt` bound when it began and ended. A `decision` additionally carries `selectedIn` edges — one per option it chose, zero or more — governed by the constraints below.

**Editing an event never changes its `status`.** A correction to what happened edits the event's content and times; whether the record still stands is its `status`, written by a lifecycle write. A replacement writes `superseded` on the earlier decision plus `endedAt` if it had not ended, so a replaced decision is findable as replaced. Correcting content that changes what the record supports marks the belief network for recalculation.

**Decision constraints (`eventKind: decision`).** A decision combines three independent axes: **extent** (`startedAt`/`endedAt` — whether the deliberation is open or ended), **record status** (`status` — planned, standing, called off, or replaced), and **selection** (`selectedIn` edges — zero or more chosen options, where zero on a standing ended decision means *decided not to choose*). Valid combinations obey three invariants (violations are refused at the write door):

- `draft` (planned, not opened) has no `endedAt` and no `selectedIn` edges.
- `deprecated` (called off) and `superseded` (replaced) require `endedAt`.
- `deprecated` never carries `selectedIn` edges; `superseded` preserves any `selectedIn` edges recorded before replacement.

**`eventStatus` and pack folds.** `eventStatus` (`scheduled` → `completed`) is an ingest marker written by session/meeting indexers — distinct from Event lifecycle `status` and deliberately outside the consistency gate. Pack-declared status folds (`kindDefs[].statuses`/`folds`) are **Object-scoped** and do not extend to Events.

> **`AgentSession` is the canonical kind for session-capture Events** (exact code spelling, capital A); `sessionCaptured` — the core kind still written by the regex capture path — is an **alias of the same concept**. Both remain valid kinds, no migration. The capture graph's `:Session` node also carries `is_episodic: true`.

### §4.6 Source

| Field | Type | Required | ISO/PROV/DC | Meaning |
|-------|------|----------|-------------|---------|
| `url` | string | ✅ | `dc:source` / `pav:retrievedFrom` | Permalink back to original — the Source's **identity**. |
| `sourceKind` | string | ✅ | — | The extensible source TYPE vocabulary — core list and pack extension point in §5. Tier-form values (T0-T4) mirror to `credibilityTier` (dual-write). The meeting kinds register NEUTRAL. |
| `credibilityTier` | string | — | — | T0-T4 credibility tier — the property the inheritance adapter reads. |
| `contentHash` | string | ✅ | `premis:messageDigest` | **Version anchor** — the digest of the content read. A differing hash on re-fetch is a **new version**, not an edit. |
| `title` | string | — | `dc:title` | Human-readable label. Defaults to `url`. |
| `ingestedAt` | ISO8601 | ✅ | `pav:importedOn` | When Tortoise first saw this source — Source's spelling of the transaction-time start `createdAt` (§4.7). |
| `updatedAt` | ISO8601 | — | `dc:modified` | Last version transition. Journalled: a hash transition emits a `SourceVersioned` record carrying `previousContentHash` and the recorded instant, and the fold reads that instant — never the replay clock. |
| `validFrom` / `validTo` | ISO8601 | — | `prov:generatedAtTime` / `prov:invalidatedAtTime` | **The CURRENT version's valid-time window** — when the content held in the world (§4.7). `validFrom` is written on the create/upsert path only, through the same hash-diff gate as `version`/`updatedAt`: a create, a stub completion, or a real transition, never a no-op re-check. A version has no content-side date of its own, which is why the observation instant is definitional here. **Absent means an open/unbounded start** — the replay never stamps one. `validTo` is a JOURNAL fact, not a node property: the node holds the current version whose window is open, so the prior version's close lives on the `SourceVersioned` record as `previousValidTo`. A `:Source` removal path, which would set the node's `validTo`, does not exist yet. |
| `expiredAt` | ISO8601 | — | — | Transaction-time expiry — when our record of this version stopped being current (§4.7). Still unwritten: no `:Source` removal path exists, and the field's meaning is exactly what that removal decision owns. A version transition does NOT set it — the window fact is `validTo`/`previousValidTo`. |
| `documentKind` | string | — | `bibo:Document` subclasses | **Genre**, when `sourceKind: document` — the core vocabulary is in §5. Distinct from `sourceKind` (§4.4). Paired with `genreConceptId` (`HAS_GENRE` → `core:documentGenres` Concept). |
| `genreConceptId` | string (`cpt_*`) | — | — | Resolved SKOS genre `:Concept` ID inside `core:documentGenres` when `sourceKind: document` (distinct from `kindConceptId`). |
| `format` | string | — | `dc:format` | Storage format (markdown, jsonl, yaml, cypher). |
| `externalId` | string | — | `dc:identifier` (external) | System-of-record ID (Slack ts, GitHub issue #). |
| `sourceDate` | ISO8601 | — | `dc:date` | Evidence-age clock for recency decay (falls back to `ingestedAt`, the pipeline-arrival proxy). |
| `provenance_spans` | JSON | — | — | Window spans derived from the capture path's `provenance_refs`. |
| `is_episodic` | bool | — | — | Quota exemption discriminator — true on the session Source. |
| `version` | integer | ✅ | — | **Monotonic version counter**, 1 at creation, +1 on each content-hash change. |
| `rawState` / `rawStateAt` | string / ISO8601 | — | — | **The raw-availability axis** — the *third* value on a source record, after identity (`url`) and version (`contentHash`), **not** a fourth kind of source. `rawState` is **recordable** as `present` (the documented way back) or `deleted` — **a deletion is an ACT**, recorded durably and BOUNDED by the deletion-marker TTL (**10 days** — metadata about the link back to the raw, never a copy of it and never a retention period on user content — **R1**, whose authority is `docs/retention-and-deletion.md`). `rawStateAt` is the instant the state was **recorded** — minted on **every** state-carrying write, including `rawState='present'`; when `rawState` is `deleted`, the marker's expiry policy is derived from it. **`offline` / `access_revoked` are CONDITIONS, observed live and NEVER stored**: an observation is **caller-supplied** at read time and never persisted, so a read holding no observation reports only the recorded act, and a condition found in stored data is not part of this axis — the availability resolution reads it fail-closed as `unrecognised`. **Read-time contract:** a recorded act WINS over any observation, so a probe can never un-delete a memory; with no observation the read reports the record it holds and always emits the entry (never an empty result standing in for an unreachable raw); expiry authorises a LATER, JOURNALLED drop of the marker and never resurrects on read. The state rides the source write and, on a **version transition**, the **`SourceVersioned`** record; the property is refused on the generic entity surface and via `props`. |
| `topics` | array | — | `dc:subject` | Topic list captured from the source. |
| `summary` | string | — | `dc:description` | Summary captured from the source. |
| `sessionId` | string | — | — | The session this source arrived in. |
| `eventId` | string | — | — | The Event that ingested this source — the 1-hop audit hop to the mechanism snapshot (§3.5). |
| `story_arc` | string | — | — | Arc continuation, for a source captured as part of a longer session narrative. |
| `sourcePath` | string | — | — | Filesystem path, for locally-ingested sources. |
| `needs_extraction` | bool | — | — | Explicit signal that this source awaits extraction — read after `doc_status`'s `captured`/`extracted` arms but before the generic retired-value arm (§4.4). `true` ⇒ pending, `false` ⇒ done, absent ⇒ "no claim", not "done". |
| `_searchText` | string | — | — | Derived full-text index field (coalesce-on-create, overwrite-on-hash-change). |
| `reliability` | float 0..1 | — | — | DERIVED query-time projection (mean of the modulated Beta prior) — a documented cache, never authoritative. |
| `reliabilityComponents` | JSON | — | — | Cache metadata: tier, decay, factor, assessment_count, derivation time. |
| `reliability_derived_at` | ISO8601 | — | — | Cache freshness stamp. |

**Versioning.** Identity is `url`; `contentHash` identifies a **version** of that identity. A re-fetched source whose content differs is a **new version, never an edit** — identity is stable, version is per-read, and the two are never conflated. The version history is append-only in the journal; the graph shows the current version, because the graph is a projection of the journal (`docs/architecture/STORAGE-ARCHITECTURE.md` → *3. The architecture: the ontology's own split, made physical*). A version transition appends a record that closes the previous version's window and records the new one; it does not rewrite an older graph node, because there is no older graph node. **A prior version's window is a journal fact, recoverable by replay** — never a second Source node per `url`.

**What supersedes is the FACTS, not the source.** A version change makes previously-extracted entities out-of-date; it does not create a Source-to-Source link. Successor facts attach to the standing `:Source` (`extractedFrom` is keyed by `url`, which a version change does not move), and earlier facts are replaced through the ordinary `CORRECTS` mechanism (§3.1). **The source is the identity; the entities are the belief.**

**Extraction is version-scoped — the link carries the version read** (§3.3a). Currency is that recorded `sourceVersion` compared against the source's current `contentHash`: a read, never a stored flag. A Point read from more than one source carries a `sourceVersion` **per link**; it is **stale if ANY** link is behind its source's current version, and current only when every link is, so partial re-extraction surfaces as staleness rather than passing silently. Derived Events, Objects, and Subjects reach their source through their own links (`references`) rather than `extractedFrom`, so **the version anchor is a Point-level guarantee** — classes whose provenance does not pass through `extractedFrom` are not version-scoped.

**Stale is a read, and `stale` is not `wrong`.** A stale entity **was true of the content that was read** and **remains standing**: supersession is deferred until the replacement exists, and when re-inference produces the successor the stale entity is superseded through `CORRECTS`. **Superseded, never deleted** — the previous belief stays queryable alongside the new one. A stale belief is strictly better than no belief: immediate removal would leave the graph asserting nothing about a subject it previously had a position on.

**A version's window is opened and the prior one closed in the same act.** The version's valid-time start is the instant it was **observed**; the `SourceVersioned` record carries both window facts — `validFrom` (the new version's open) and `previousValidTo` (the prior version's close) — the **same instant by construction**, so the chain is exactly contiguous. The window is **half-open, `[validFrom, validTo)`**: `previousValidTo == validFrom` places the shared instant in exactly one version. A `:Source` reader must **not** reuse the Point lane's closed predicate (`_covers`), which would double-cover that instant. `previousValidTo` is record-only. **Closing the interval is part of the write** — an unclosed `validTo` reads as "still true" indefinitely, so the record that opens a new version closes the old one in the same act, never as a later repair.

**`updatedAt` records the last version transition; it is not a currency flag.**

> **Document `:Source` scoping:** a document `:Source` is written by different paths from a provenance `:Source`. `sourceKind` is stamped `'document'` CREATE-ONLY (`coalesce`, preserving any existing kind) by every document writer; `contentHash` and `version` are populated on content-reading paths through a preserve/replace gate, so a metadata-only document node may hold `contentHash = NULL` until extraction.
>
> | REQUIRED field | on a document `:Source` |
> |---|---|
> | `sourceKind` | ✅ Always stamped `'document'` CREATE-ONLY (`coalesce`, never overwriting an existing kind) |
> | `contentHash` / `version` | ⚠️ Conditional on content read — populated together via a preserve/replace gate when content is read; a metadata-only document node may hold `contentHash = NULL` until extraction |
>
> Stamping `sourceKind: 'document'` does **not** move credibility: a document node resolves no tier, and the word-point un-freeze requires a resolved evidence body, so a word Point whose only source is a neutral document keeps its authored baseline. It **does** change candidate generation: `sourceKind` is a registered kind, so the **cross-lens** candidate pool admits Points extracted from documents.
>
> - **Writer-by-writer coverage:** `docs/architecture/STORAGE-ARCHITECTURE.md` → *Document `:Source` scoping*
> - **Version-record journaling & window replay:** `docs/architecture/STORAGE-ARCHITECTURE.md` → *The version record — both halves*
> - **Per-field recorded vs recomputable split:** `docs/durability-posture.md` → *Derived properties that are STORED, not recomputed* (R2)

### §4.7 Temporal Model (canonical)

**Every entity answers two orthogonal temporal questions, and supersession is a third, separate fact. One canonical name per slot.** This section is authoritative — never infer a temporal slot from a field's spelling.

**Axis 1 — Valid time: "when did this hold in the world?"** The fact's own window, independent of when Tortoise learned it. Canonical pair: `validFrom` / `validTo`.

| Slot | Canonical name | Standard | Notes |
|------|----------------|----------|-------|
| start | `validFrom` | `prov:generatedAtTime` | Populated by the date-carrying write paths only; an undated write stamps **no** `validFrom`, so an **absent** `validFrom` means an **open/unbounded start** — the write wall clock is never borrowed as a start. A value that names no instant inherits the same reading: *no start recorded*, not a lower bound. The `validFrom` → `createdAt` chain is a **render fallback**, never a create-time stamp. |
| end | `validTo` | `prov:invalidatedAtTime` | On supersession, set to the successor's `validFrom` **when the successor carries one** — the contiguous Graphiti (Zep) intent: the old fact stops being true when the new one starts being true. An undated successor falls back to its `createdAt`, then `now`, so the windows overlap rather than being exactly contiguous. Exact contiguity requires a successor `validFrom` (`valid_from` kwarg → successor `validFrom` → successor `createdAt` → `now`). The kwarg is a **claim**, not an unconditional override: when the successor carries a stored `validFrom` both must be **parseable** timestamps naming the **same instant**, else the write raises before any mutation. For an undated successor, an unparseable string `valid_from` kwarg falls through to the successor's `createdAt` (which itself requires an orderable value, else `now`); a numeric `valid_from` kwarg is a deliberate residual exemption whose `str()` form `_covers` still cannot order. The resolved end is additionally checked against the PREDECESSOR's own `validFrom`: when both order and the end is strictly earlier, the write raises before any mutation, because an inverted window is satisfied by no query instant and the predecessor would be unreachable from every read surface — equality (a zero-length predecessor window) remains legal. An unorderable bound on either side is not compared: it names no instant, so a refusal would rest on a lexicographic accident. `invalidate_point` instead stamps `validTo = now` (no successor ⇒ no contiguity) and refuses when a stored `validFrom` is after `now`; the window-agnostic route is the retraction path. |

> **The coverage boundary is stated here because it was not (#7818).** The read path that answers *"what was true at `t`"* (`get_historical_knowledge`'s `_covers`) treats a window `[vF, vT]` as covering `t` iff `vF <= t <= vT`, an absent bound read as open — the rule `commit_schema.validate_validity_window` declares, pinning `t == vT` **and** a zero-length `[t, t]` as covering. Two consequences, stated so they are not rediscovered as defects:
>
> - **A well-formed contiguous chain has ONE shared instant.** For `P[vP, vC] ← C[vC, ∞)` — the shape every dated supersession writes — `t == vC` is covered by BOTH windows, so the read reports `status="ambiguous"` with two `candidates` there. That is the closed-interval consequence, not corruption. The instant is also **entry-point-dependent**: entering from the successor reports two candidates, while entering from the predecessor — whose CORRECTS walk is backwards-only — resolves to the predecessor alone. A chain-local tie-break is therefore not a route: it makes the answer depend on the id you enter from.
> - **The `validTo` row's prose describes a DIFFERENT (half-open) reading.** *"The old fact stops being true when the new one starts being true"* is `[vF, vT)`; the code is closed `[vF, vT]`. Which is canonical is an **open decision** — flip to half-open, accept the closed ambiguity, or a third shape — tracked at **#7818**. Until it is decided, a shared boundary instant is a known property of the closed reading, not a defect to patch reader-by-reader. The flip is **not a predicate-only change**: a zero-length `[t, t]` window is already persistable, and this closed `_covers` covers exactly one instant — at `t` the read answers `status="found"`. Under `[vF, vT)` that window covers **no** instant and the same read answers `status="absent"`, while the `malformed` flag stays **silent**, because that detection is strictly inverted (`validTo < validFrom` — `_inverted` returning `kt < kf`, so an equal pair is not inverted). Both predicates are cited by **symbol**, never by line number. A half-open `_covers` therefore needs the well-formed-**empty** signal *together with* it, as a reply state of its own.
>
> **A start that names no instant means no start was recorded.** A stored `validFrom` that cannot be ordered — an empty value, or text that is not an instant — is not a lower bound: the window runs from the beginning of time, the same answer an absent property gives. The read path skips the lower bound rather than ordering the value, because binding it would put the window after every parseable instant, so it would cover nothing. The write boundary **warns** and stores it anyway — a warning, never a refusal, because a legacy point must stay supersedable until its window is repaired.
>
> **An end that names no instant bounds nothing and reports `end_state: "unknown"` (owner ruling `#9202`, Option B).** An unorderable `validTo` is never ordered lexicographically — `_covers` skips the arm, so even an unparseable query probe is covered — and reports `end_state: "unknown"` (an un-datable end: the fact ended at a time we cannot pin, identical to `validToPrecision = 'unknown'` with no `validTo`), firing the reply-level `end_state_unknown` and `indeterminate_end_ids` flags so a caller learns the window cannot be excluded rather than that it is still true. **`END_KNOWN` means dated, not merely present** (gated on the bound's own orderability so bound and state cannot contradict each other), and **`END_OPEN` stays strictly reserved for an ABSENT end**: a stored end value is an *asserted* end, so reading it as still-true is the fabricated-coverage hazard this vocabulary exists to prevent.

**Per-end precision and the 3-state end.** The window pair carries an **additive** precision layer: `validFromPrecision` / `validToPrecision` ∈ {`year`, `month`, `day`}, plus the **end-only** marker `validToPrecision = 'unknown'`. The vocabulary and the one validator live in `tortoise/validity.py`. Precision is metadata about **how precisely the bound is known** — the stored bound is unchanged — and a legacy bare-ISO bound with no precision property reads as `day` with no migration. The END is **three-valued**: `open` (`validTo` absent, no precision — still true), `known` (`validTo` present and **dated**), and `unknown` (the declared `validToPrecision = 'unknown'` with **no** `validTo`, or a stored `validTo` that names no instant — the window ended but at a time we cannot pin, so **no date is fabricated**). Every window-consuming read path emits the same `valid_from_precision` / `valid_to_precision` / `end_state` block, and a covering candidate whose end is `unknown` sets `end_state_unknown` and `indeterminate_end_ids` on the reply. `unknown` is END-only: a window with no datable start is not a window. **A declaration annotates a bound; it cannot summon one** — so both the declared token and the legacy `day` default sit behind the same orderability gate on a PRESENT bound, and a supersession inherits the successor's declared START precision onto the predecessor's END only when that end came from the successor's own `validFrom` (or a `valid_from` kwarg naming the same instant); when the resolution ladder falls through to `createdAt`/`now`, the end is stamped with **no** precision property.

**Point's `when` is not a second valid-time slot.** `when` (§4.1) is the **occurrence-date input** the hosted commit path copies verbatim into `validFrom` on the same node. `validFrom` and the payload's occurrence date are **one slot under two spellings**.

**Axis 2 — Transaction time: "when did our record of it exist?"** The graph-write clock. Canonical pair: `createdAt` / `expiredAt`.

| Slot | Canonical name | Standard | Notes |
|------|----------------|----------|-------|
| start | `createdAt` | graph-write clock (not a PROV time property) | `ingestedAt` is Source's spelling of this slot; `capturedAt` is Event's — both are this slot, never a second axis. |
| end | `expiredAt` | graph-write clock (not a PROV time property) | When our **record** stopped being current (termination), not *why* it did. |

**Event's named alias (deliberate — do NOT rename).** Event spells the valid-time pair `startedAt` / `endedAt`: for an occurrence, "started/ended" is the natural reading. It is **the same concept as `validFrom`/`validTo`** — an explicit alias mapped to OWL-Time and `prov:startedAtTime` (§12) — not a third axis. Event's transaction-time start is `capturedAt`; Event declares no transaction-time end.

**Planning horizons are pack-level containers over Core valid time.** Core retains the canonical valid-time intervals (`validFrom` / `validTo`) on entities; an institutional planning horizon is an optional Domain-Pack Object, `product-strategy:planningCycle` (mirroring `pm:sprint`), not a new Core entity kind. A planning cycle is an OWL-Time `ProperInterval`-like temporal container (aligned with DOLCE DnS `Plan` / `Situation`, Semantic Arts `gist:TimeInterval`, and BFO temporal regions; §12). **Single source-of-truth inheritance:** an entity linked to a `product-strategy:planningCycle` inherits the cycle's `[validFrom, validTo]` by default unless it carries an explicit override window; an override that falls outside its parent cycle's bounds emits a **non-blocking temporal drift advisory** rather than silently allowing schedule drift. **Boundary semantics** (`[vF, vT]` closed vs. `[vF, vT)` half-open) remain owned by **#7818** and are not changed here.

**Supersession — a third, separate fact.** "When was it replaced?" (implies a successor) is not the expiry axis. `supersededAt` (Object, Subject) is its own concept and **coexists with `expiredAt`**: an Object or Subject can be superseded at T1 and expire at T2, so both apply and neither implies the other. Points record the same fact differently — `status='superseded'`, **not** `supersededAt`. The `outdated` flag and the `CORRECTS` edge are shared with invalidation and do **not** identify a supersession on their own: a reader following them alone classifies every invalidated Point as superseded.

**Per-type presence (canonical matrix)** — ✅ implemented · ⚠️ partial · ❌ declared, not built:

| Slot | Point | Subject | Object | Event | Source |
|------|-------|---------|--------|-------|--------|
| valid start | `validFrom` ⚠️ | `validFrom` ⚠️ § | `validFrom` ⚠️ § | `startedAt` ✅ (alias) | `validFrom` ⚠️ † |
| valid end | `validTo` ✅ | `validTo` ✅ § | `validTo` ✅ § | `endedAt` ✅ (alias) | `validTo` ⚠️ † |
| txn start | `createdAt` ✅ | `createdAt` ✅ | `createdAt` ✅ | `capturedAt` ⚠️ | `ingestedAt` ✅ |
| txn end | `expiredAt` ✅ | `expiredAt` ❌ | `expiredAt` ❌ | — | `expiredAt` ❌ † |
| supersession | `status='superseded'` ✅ ‡ | `supersededAt` ✅ | `supersededAt` ✅ | — | — |

> † **A source's temporal slots are the Source column's.** No `:Object`-labelled write path reaches a Source, so the Object-labelled supersession fold cannot stamp a Source — **Source supersession is unreachable, not merely unimplemented (`—`)**. Both Source window rows are **⚠️, not ✅, for two different reasons**: the valid **start** is written on the create/upsert path only (a stub mints none, and absent ⇒ open start; the document and session-capture writers move the version anchor **without** the window, so a stamped source can carry a present-but-stale start), and the valid **end** is a **record-only** fact, because the node holds the CURRENT version whose window is open — a node `validTo` would need a `:Source` **removal** path that does not exist yet, the same decision that owns `expiredAt`.
>
> **Point valid start is ⚠️, not ✅** — populated by the date-carrying write paths only; an undated session stamps no `validFrom` at all, so absent is an **open start** and the write wall clock is never borrowed. `validFrom` → `createdAt` is a *render* fallback, not a stamp. The open start is why the supersession **end** is conditional too: an undated successor contributes its `createdAt`, so its overlap with the old window is the open start's consequence — never read contiguity as unconditional.
>
> § **Subject/Object window.** Valid **start** is ⚠️, not ✅ — written only when a caller supplies one (a create/upsert records it and replay restores it); an undated write stamps no `validFrom`, so absent is an **open start**. Valid **end** is ✅: supersession sets `validTo` to the successor's valid-time start (`validFrom` when orderable, else `createdAt`, else `now`), refuses an inverted window (`validTo < validFrom`) before any mutation, and leaves `expiredAt` alone. `expiredAt` itself stays ❌ — it needs the removal path, the same open decision the Source column names.
>
> ‡ **Point supersession discriminator.** Supersession and invalidation write the **same** four markers — `outdated=true`, `validTo`, `expiredAt`, and a `CORRECTS` edge. Only `status='superseded'` separates them.

**Cross-Entity Field Map** (non-temporal fields; the matrix above is authoritative for temporal slots):

| Field | Point | Subject | Object | Event | Source |
|-------|-------|---------|--------|-------|--------|
| `id` | ✅ | ✅ | ✅ | ✅ `eventId` | ✅ `url` |
| kind tag | `pointKind` | `subjectKind` | `objectKind` | `eventKind` | `sourceKind` **(+ `documentKind` — the GENRE axis)** |
| name/title | — | `name` | `name` | — | `title` |
| `updatedAt` | ✅ | ❌ | ❌ | — | ✅ |
| responsibility | `authoredBy` | — | edge (§3.5–§3.6) | — | — |
| ownership / management | — | — | edge (§3.6) | — | — |
| format | — | — | — | `format` | **✅ `format` belongs here** — Source's storage format |
| about edges | ✅ | — | ✅ | ✅ | — |
| status | `status` | `status` | `status` (fold cache) | `status` | — |

### §4.8 The `:Session` capture container (canonical)

The **`:Session`** node is the capture container: the durable record of one captured session, holding the capture-attempt outcome and the entity-link counters, and connecting its turn `Point`s by `CONTAINS`. Unlike the entity types above it is **written by many components, each owning a different property subset** — the two capture lanes, the derived-commit pipeline, the index-run re-link, the demo seeder, the longmem-eval ingestors, and the journal folds that re-create the node on replay.

**The machine declaration is `tortoise/session_schema.py`** (`SESSION_PROPERTIES` / `SESSION_WRITERS` / `SESSION_PROPERTY_OWNERS`). It is authoritative for the property set and the owner of each property; this section is its doc mirror, and the retrofit audit re-runs the writer predicate over the tracked tree and fails on drift in either direction. The per-property owners below **mirror that declaration** and are pinned against it (an owner cell that disagrees fails the test); a property with no owning writer is an import-time assertion failure, never a silently-empty cell.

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
| `capture_ok` | `_capture_abandoned_marker`, `_run_capture_terminal_write`, `_rebuild_all_replay`, `_fold_session_recorded`, `_stamp_capture_attempt_state` |
| `capture_extractor` | `_capture_abandoned_marker`, `_run_capture_terminal_write`, `_rebuild_all_replay`, `_fold_session_recorded`, `_stamp_capture_attempt_state` |
| `capture_extraction_phase` | `_capture_abandoned_marker`, `_clear_capture_phase`, `_rebuild_all_replay`, `_run_capture_terminal_write`, `_write_capture_phase` |
| `capture_extraction_phase_at` | `_capture_abandoned_marker`, `_clear_capture_phase`, `_rebuild_all_replay`, `_run_capture_terminal_write`, `_write_capture_phase` |
| `capture_diagnostics` | `_run_capture_terminal_write`, `_stamp_capture_attempt_state`, `_fold_session_recorded`, `_rebuild_all_replay` |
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

**Who is an owner in this table.** A writer owns a property when it carries a `SET <alias>.<prop>` clause for it. A property used only as a `MERGE` key is **not** attributed — so the `id` row names the replay fold (whose `SET s += $props` restores the whole schema) and not the writers whose `MERGE (s:Session {id: …})` mints the key.

**The one write primitive.** Every capture lane funnels through `_write_session_and_turns` plus the one turn store `_TURN_WRITE_CYPHER`; the hosted capture handler holds no copy of the MERGE text and adds only its own **outcome** counters, as does the SDK's private capture door. The replay fold is the one writer whose property set IS the whole schema, declared as such rather than enumerated.

**Recorded honest gaps.** Three retrofit divergences — a `turn_count` shortfall under `capture_ok = true`, pre/post-verification-read ordering of `capture_ok`, and an `entity_links_created` under-count (plus the `turns_record_held` bucket for armed captures with no turn node) — are **recorded, not rewritten**. The reasoning per class, and the ruling that a turn's text may live in the record with no turn node, are in `ONTOLOGY-CHANGELOG.md` → *`:Session` retrofit — the recorded honest gaps*.

---

### §4.9 ConceptScheme and Concept (SKOS Taxonomy Carriers)

First-class SKOS taxonomy metadata lives as `:ConceptScheme` and `:Concept` nodes in the graph alongside the five entity types. Taxonomy nodes and edges define classification, hierarchy, and topic organization; they carry no epistemic posterior (`ep_alpha`/`ep_beta`) and never participate in EP confidence propagation.

**`:ConceptScheme`**

| Field | Type | Required | Standard | Meaning |
|-------|------|----------|----------|---------|
| `id` | string | ✅ | `dc:identifier` | Deterministic `cs_<slug>` for core schemes, or generated ID. |
| `slug` | string | ✅ | — | Unique scheme slug (e.g., `core:objectTypes`, `core:subjectTypes`, `core:pointTypes`, `core:eventTypes`, `core:sourceTypes`, `core:documentGenres`, or topic scheme slug). |
| `role` | enum: `kind` \| `topic` | ✅ | — | `kind` = type/genre schemes backing `HAS_KIND`/`HAS_GENRE`; `topic` = subject/tag schemes backing `TAGGED`. |
| `governanceMode` | enum: `open` \| `governed` \| `locked` | ✅ | — | Controls runtime Concept/link mutations: `open` (default for topic schemes — free runtime creates/links), `governed` (core type schemes — runtime may add narrower leaf Concepts under live parents with empty `behavior`, never alter core/pack Concepts or `behavior`), `locked` (admin/pack-only writes). |
| `title` | string | ✅ | `dcterms:title` | Human-readable scheme title. |
| `description` | string | — | `dcterms:description` | Scheme scope description. |

**`:Concept`**

| Field | Type | Required | Standard | Meaning |
|-------|------|----------|----------|---------|
| `id` | string | ✅ | `dc:identifier` | Deterministic `cpt_<sha256[:16]>` over `(schemeSlug, slug)` for `core`/`pack`/`admin` origins; ULID for `runtime` origin. |
| `schemeId` | string | ✅ | `skos:inScheme` | Owning `:ConceptScheme.id`. |
| `slug` | string | ✅ | — | Canonical slug (`core:<kind>` or `<namespace>:<kind>` for `kind` schemes; normalized tag slug for `topic` schemes). |
| `prefLabel` | string | ✅ | `skos:prefLabel` | Canonical human display label (unique per scheme for live concepts). |
| `altLabels` | list[string] | — | `skos:altLabel` | Alternative labels, classifier synonyms, and read-only legacy spelling aliases (`agent-ops:rule`, `dev:requirement`, `dev:deployment`, `product-strategy:architecture`). |
| `definition` | string | — | `skos:definition` | Formal definition of what the concept represents (prompt material for extraction). |
| `scopeNote` | string | — | `skos:scopeNote` | Usage boundary and disambiguation note vs sibling concepts. |
| `status` | enum: `live` \| `deprecated` \| `superseded` | ✅ | `pav:status` | Concept lifecycle. `superseded` records `supersededBy` pointing to the replacement concept ID and resolves deterministically via `CONCEPT_SUPERSEDED` traversal. `deprecated` concepts remain readable/resolvable for historical data but are excluded from active extraction menus. |
| `supersededBy` | string (`cpt_*`) | — | `dcterms:isReplacedBy` | Successor Concept ID when `status = 'superseded'`. |
| `origin` | enum: `core` \| `pack` \| `admin` \| `runtime` | ✅ | — | Authority level that created the concept. |
| `behavior` | JSON map | — | — | Pack/admin-only operational hooks (`pipeline`, `folds`, `values`, `credibilityTier`, `enforcement`, `examples`, `nearMisses`, `extractable`, `storeAs`). Empty `{}` for `runtime` concepts; effective behavior inherits along single-valued `BROADER` paths and fails closed if multi-parent behaviors conflict. |

---

## §5. Core Kind Vocabulary

All core entity kinds and document genres are represented as governed `:Concept` nodes in six core Type Schemes (`schemeRole: kind`, `governanceMode: governed`): `core:objectTypes` (`core:Object`), `core:subjectTypes` (`core:Subject`), `core:pointTypes` (`core:Point`), `core:eventTypes` (`core:Event`), `core:sourceTypes` (`core:Source`), and `core:documentGenres` (`core:Document`).

### Point Kind Vocabulary (core)

```text
statement    # the LOGIC layer — THE live extraction write kind (state-centric)
decision, vision, strategy, plan, goal, target, observation, hypothesis, humanApproval, event   # LEGACY write kinds (write-compat only; deprecated in core:pointTypes)
```

> **State-centric alignment:** Points are the LOGIC layer only, and the logic has one live SKOS Concept in `core:pointTypes`: **`core:statement`** — the asserted belief. `hypothesis`, `observation`, `vision`, `goal`, `plan`, `strategy`, `target`, and `decision` carry `status: deprecated` in `core:pointTypes` (archived from active extraction menus while remaining readable for historical graphs); `humanApproval`/`decision` are TIMELINE kinds → Event nodes; `vision`/`strategy`/`plan`/`goal`/`target` are STATE kinds → Object kinds; `event` is removed (episodic records are Event nodes with eventKind `occurrence`/`turn`).

**Hypothesis.** A `statement` plays the role of a hypothesis—derived from context rather than a stored kind or flag, and independent of confidence—when it is a candidate answer or explanation for an open question, a premise a strategy or plan relies on, or the target of a `tests` link (§3.2).

> **Pack point kinds — `marketing:talkingPoint` (`D6`).** A pack may declare a specialized Point kind in `core:pointTypes` as a SKOS `BROADER` child of `core:statement`. `marketing:talkingPoint` is the strategic-claim portfolio kind: each node carries EP confidence and variance, a lifecycle status (`active` | `invalidated` | `retracted`) with an optional invalidation reason, and tags, and it participates in `supports` (`IMPL`) / `refutes` (`NAND`) relations and core `tests` targeting via `BROADER core:statement`.
>
> **`D4` two-tier memory boundary (OVERRIDES literal marketing-pack durability).** Raw daily post bodies, raw reply text, and bulk scraped competitor feeds stay **outside** Tortoise's epistemic graph in DMeer's Tier-1 embedded SQLite (`D4`, decision `1a2b04922d8`). Tortoise receives only distilled talking-point IDs, edit-drift telemetry, and aggregate metric snapshots through the vendor-agnostic `OutcomeSink` (`dmeer.outcome_sink.v1`); the `marketing:talkingPoint` portfolio is read through `tortoise.talking_points.v1`.
>
> **The point↔object and point↔event kind overlap is CORRECT, not compatibility residue.** Four kinds sit in BOTH the point and object sets — `goal`, `plan`, `strategy`, `target` — and `decision` and `humanApproval` sit in both the point and event sets. Confidence (EP) propagates across `:Point`, `:Subject`, `:Object` and `:Event`, so a belief written as an Object or Event is genuinely epistemic and must propagate. Do NOT clean up the overlap as legacy — it is the layer split being unwound. The *operator* node itself stays `:Point {is_operator:true}`; only its children and targets may be any of the four labels.
>
> **Sanctioned gloss — "claim".** Where **"claim"** names a belief node it is a **logic-layer Point** — the asserted belief (`pointKind: statement`). It is the sanctioned plain-English gloss used where "Point" would read as internal jargon. **It is not a distinct kind:** there is no `claim` type and no `claim` pointKind, and `claim` is never a canonical node write value — the SDK's kind vocabulary is deliberately open (an unrecognized kind is accepted with a warning), so this is a vocabulary rule, not an enforced write rejection. Word-carrying identifiers (`claim_id`, pack manifest `storeAs: claim`) are untouched — they are slot/bucket names, not node kinds.

### Object Kind Vocabulary (core)

```text
Project, WorkItem, Problem, tag, user, skill, tool, workflow, agreement, standard, other,
strategy, plan, goal, target,   # commitment-state family — states that
                                # commitments produce; carry lifecycle + derived confidence
indicator                       # a measured quantity — a DEFINITION: it names what is measured
                                # (unit, source, cadence, owner) and carries NO pass/fail. A
                                # reading is a separate append-only `:Event`; the verdict belongs to
                                # the derived state, never to the definition. GENERAL, not
                                # dev-scoped — a domain pack's metric family is a SUBCLASS of it
                                # (`dev:doraMetric`), never a second kind for the same concept.
                                # `metric` is not a kind: metric ≡ indicator.
outcome                         # the REALISED end state — what actually changed, and why.
                                # Genus: a state. Differentia:
                                # the one the work PRODUCED, so it is not a `goal` (the INTENDED
                                # end — it exists before the outcome does), not an `indicator`
                                # (the MEASURE — a definition), and not a reading of an indicator
                                # (one measurement: a number, not a change). You can move an
                                # indicator WITHOUT an outcome, which is why business
                                # architecture keeps the word.
                                # Rule (#15674, owner decision 2026-12-10): an outcome may
                                # match a goal or diverge widely from it (positive or negative).
                                # When a pre-stated `goal` is reached, update its status
                                # (`goalState: met`) AND record an `outcome` as the realised
                                # result, linked to the goal or Event that brought it about when
                                # applicable — a goal's status alone is not a substitute for an
                                # outcome. Output is the direct thing produced (carried by the
                                # `produces` edge), distinct from the realised outcome.
rule                            # an atomic, durable operational directive or invariant
                                # governing how people, teams, or systems act (distinct from
                                # `core:standard`, which is a formalized specification or
                                # benchmark). Direct child of `core:Object`, linked `RELATED`
                                # to `core:standard`. Carries `agent-ops:rule` as read alias.
```

> **Additional `core:objectTypes` SKOS concepts:** `core:budget` (`broader: core:Object` — spending envelope, cost cap, or financial allocation) lives in `core:objectTypes` alongside the canonical object kinds above. `core:risk` (`broader: core:Object` — an uncertain event or condition that, if it occurs, has a positive or negative effect on one or more objectives) is promoted directly under `core:Object`, carrying `dev:risk` as a backward-compatible read alias (`altLabels`), mirroring `core:rule` / `agent-ops:rule`. `core:tag` carries `status: deprecated` in `core:objectTypes` (superseded by Topic Concepts, §3.2 / §4.9).
>
> **`core:user` deprecation & 3-level external System-of-Record abstraction boundary (`#16895`).** `user` carries `status: deprecated` in `core:objectTypes` (mirroring `core:tag` — excluded from active extraction menus while stored historical `user` nodes remain readable and `uses` stays the `access(read)` alias, §8). Sales and marketing operations map external Systems of Record (`#16632` `externalIds`, `#16682` Dual-Layer Canonical External Systems of Record) at three distinct abstraction levels rather than connecting bulk individual end-users into the belief graph: (1) **market/demand groupings** (`product-strategy:customerSegment`, `gtm:icp`, `marketing:audience`) at Spine altitude as targets of strategy, features, and campaigns; (2) **commercial accounts, deals, and epistemically material stakeholders** (`product-strategy:customer` Subjects for accounts/organizations, `gtm:deal` Objects for commercial agreements, and `core:naturalPerson` / `core:role` Subjects only for named decision-makers, champions, or owners) mapped to external records via `externalIds`; and (3) **bulk individual end-users, contacts, and lead rows**, which stay in their external Systems of Record and attach to Tortoise only at the aggregate/observation layer via `:Source` provenance anchors and `Event -> aboutObject -> core:indicator` readings (§3.2, §5, §8). Aligned with Semantic Arts `gist` Party-Role, OntoUML Rigid `«Kind»` vs. Anti-Rigid `«Role»`, and OMG Commons/FIBO PartyRole (§12).
>
> **Problem family:** `Problem` = a deviation between actual and desired state (anchored in a core `standard`, SLO/target, or declared need). Packs subclass it via SKOS `BROADER` (`dev:bug`, `dev:technicalDebt`, `product-strategy:customerProblem`), while `dev:incident` and `core:risk` live directly under `core:Object` (related to defects via `causes`, not subtypes of `Problem`). `core:risk` carries `dev:risk` as a backward-compatible read alias (`altLabels`). `core:rule` likewise sits directly under `core:Object` (`RELATED` to `core:standard`, not `BROADER`).
>
> **State kinds:** `strategy`/`plan`/`goal`/`target` are STATE objects (superseded when a new commitment lands — the old strategy is deprecated, the new one promoted). The `product-strategy` option/state kinds (`useCase`, `userJourney`, `jobToBeDone`, `valueProposition`, `feature`, `requirement`, `component`, `interface`, `market`, `customerSegment`) live in `core:objectTypes` via `packs/product-strategy/manifest.yaml`, while `product-strategy:customer` and `product-strategy:competitor` live in `core:subjectTypes` under `core:Subject`. Object kinds carry an Object `status` and derived confidence (§11), never an `ep_alpha`/`ep_beta` of their own.
>
> **The commitment-state kinds carry two orthogonal fields.** `status` is the claim **lifecycle** (§4.0) — whether the node is promoted for use. `goalState` is the goal's **achievement** state — the closed vocabulary in §4.0. `guideline` is **not** an achievement: whether a goal is directional is a question about **priority**, which has no design yet. The two must not be conflated: a goal that reads `status='met'` is a lifecycle violation, and `goalState` is never `draft`/`live`. Because a **draft Point that is only ever a TARGET is EP-inert** while convergence is still reported, a `goal`-kind **Point** created without an explicit status is **born live** — a goal that can never influence a verdict must not be creatable by default. The canonical representation of a goal remains an **Object**; the born-live rule is the legacy-Point-leg safety net.
>
> **Legacy extraction subset:** the Phase-2 entity stage in `tortoise/extractor.py` (`_OBJECT_KIND_VOCAB`) intentionally supports a narrower 16-kind subset only — it omits the four commitment-state kinds, which are extraction surfaces of `extractor_v2.CORE_OBJECT_KEYS`; the legacy path collapses any that still appear to `other`. `indicator`, `outcome`, `rule`, `budget`, and `risk` (`core:budget`, `core:risk`) ARE in that 16-kind subset, so the omission set across all 20 core Object kinds stays exactly the four commitment-state kinds. A core Object kind added later belongs in this subset too, or it silently widens the documented gap.

### Governance Enforcement (`enforcement` — hard constraints vs. soft preferences)

Governance kinds carry an orthogonal instance property **`enforcement`: `"hard" | "soft"`**, defaulting to **`"soft"`** when omitted so existing graphs experience zero silent behavior change. The property applies to the existing governance kinds — `core:rule`, `core:standard`, `core:agreement`, and `product-strategy:requirement` — and introduces **no new Core entity kind**. `"hard"` marks a constraint that disqualifies a violating candidate before probabilistic belief ranking; `"soft"` marks a preference that participates in the belief ranking like any other consideration.

**Pre-ranking feasibility gate.** Option ranking (`tortoise_rank_options`, SDK `_rank_options`) evaluates `enforcement: "hard"` constraints linked to candidate options **before** probabilistic belief ranking, so a high-scoring soft benefit can never silently override a legal, security, or regulatory red line. The gate is deterministic, not belief-weighted. **Never silently hide a disqualified option:** it is surfaced in an explicit `infeasible` / `violated_constraints` section with links to the blocking constraint nodes, and a waiver is reversible via a `decision` + `approvedBy` record.

Aligned external standards: OMG BMM (Business Policy vs. Rule), SBVR Enforcement Levels, W3C ODRL (`Prohibition` / `Duty`), LegalRuleML, Palantir Foundry Submission Criteria, SHACL, and ASPIC+ (§12).

### Event Kind Vocabulary (core)

```text
meeting, decision, experiment, deployment, review, friction, extraction,
documentCreated, roleCreated, pointAdded, sessionCaptured, AgentSession, humanApproval,
milestone,          # a milestone is REACHED at a moment — core event, not an Object kind
occurrence, turn    # occurrence = generic extracted occurrence;
                    # turn = capture turn records (legacy pointKind 'event' is retired)
```

> **`decision` is a LIFECYCLE-BEARING event — the process, not the instant of choosing.** A deliberation opens, is worked, and closes; the record exists before the work does. It carries `startedAt`/`endedAt`, its **menu** as `consideredIn` edges and its **selection** as `selectedIn` edges, and its `status` is one of the four lifecycle words (§4.0). Valid combinations of `endedAt`, `status`, and `selectedIn` obey the constraints in §4.5; any violation is refused at the write door.
>
> **A decision's options are ordinary entities, never a kind:** an option is whatever entity plays that role, and a candidate that does not exist yet is a `draft` entity. The role the entity played **in this decision** — weighed, selected, passed over — is per-decision and never a global flag; `live` never implies "selected here".
>
> **`AgentSession`** (exact code spelling) is the canonical kind for session-capture Events; `sessionCaptured` is an **alias of the same concept** — both remain valid kinds, no migration.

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

> **`agent` is an ACTOR, not a mechanism.** An `agent` Subject is the non-human identity whose assertions can be attributed (`authoredBy → Subject`) — a software/AI agent, aligned with W3C PROV-O `prov:SoftwareAgent`. The **harness or tool that ran** is still an `Object` (`tool`): the mechanism, not the asserting identity. Anonymous assertions leave `authoredBy` absent — no synthetic "unknown agent" Subject is ever minted.
>
> **Account layer vs in-graph Subjects:** the `organization` / `team` kinds above (and their §6 subclasses) are **in-graph Subjects inside a memory** — semantically distinct from the control-plane account unit that owns the graph(s), the **organization account** (billing/tenure; legacy code/API/DB identifiers still read "team").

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

> `sourceKind` is the extensible source TYPE vocabulary — pack-declared kinds resolve to a tier ONLY via explicit registration or an explicit `credibilityTier` assignment; **unknown kinds stay neutral** (no inheritance). Connector kinds register explicitly neutral, so connector Source materialization never alters EP inheritance. The Beta-prior mapping (T0=(10,1), T1=(5,1), T2=(3,1), T3=(2,1), T4=(1.1,1)) is the validated model. **Expansion-pack kinds live in the packs, not here.** The meeting-capture kinds (`meeting_transcript` raw/first-hand, `meeting_minutes` structured/mediated) are registered source kinds, both **NEUTRAL** — operational captures sit outside the research-evidence ladder, so they inherit no tier; pack manifests may declare both in `extraction.sourceTypes` (the validator unions the registry). `sourceKind: agentSession` is a registered source-type VALUE (the four-node capture model's session Source carries it). Credibility-tier inheritance is keyed on **sourceKind**.
>
> **Universal unsourced default (`50%`):** Every claim, entity, decision option, or relevance modifier Point with no `:Source` and no arguments starts at exact `50%` (`Beta(1, 1)`), with no kind-specific baseline exceptions. The `T0`–`T4` source credibility ladder (`52%`–`91%`) applies strictly to claims backed by real `:Source` nodes, with diminishing returns across multiple sources so quality outweighs quantity.

### Response-Contract Vocabulary (why-layer)

Additive response-contract labels — NOT new entity kinds. Registered so the why-block assembly and its contract tests share one vocabulary.

```text
dig_deeper kinds   supports | nand | superseded | tradeoff     # dig_deeper[k].kind (deterministic labels, never LLM prose)
dig_deeper labels  read supports · read the counterargument (NAND)
                   · see what changed · weigh the alternatives  # derived from kind + target verb phrases
why-block sections why · conflicts · supersession · tradeoffs · dig_deeper · warnings   # enriched-item additive keys
conflict severity  high | medium | null                         # deterministic from the counter-claim's persisted EP mean
                                                               # high ⟺ mean ≥ 0.6 (repo high-confidence bar); else medium
                                                               # null ⟺ the counter-claim has NO persisted belief: there is
                                                               # nothing to grade, so it sorts AFTER every graded severity instead of
                                                               # taking `medium` on a fabricated neutral 0.5
tradeoffs[].ep_weight  float | null                            # the alternative's persisted belief mean, or null when it has NO
                                                               # persisted belief (never a fabricated neutral). The ONE precedence
                                                               # every surface shares (`n.confidence` mirror first, then the
                                                               # persisted α/β mean), so this value always equals the `ep` block's
                                                               # `confidence_mean` for the same alternative. `null` sorts a
                                                               # tradeoff AFTER every weighed alternative, and
                                                               # `mitigation`/`operator_id` may be null beside it
degraded_reason    timeout | assembly_error | breaker_open      # degradations only; clean empty = null + empty arrays
```

### Point Status Vocabulary (canonical)

| Status | Kind | Transitions to | Notes |
|--------|------|----------------|-------|
| `draft` | initial (opt-in) | `live`, `deprecated`, `superseded` | Inert for EP computation; promoted by `promote_point` / `update_point(status='live')`, and — for its OWN minted ids — by the capture ingest pass. An AUTHOR-explicit draft on a folded/pre-existing point is never retro-promoted. A no-status `create_point` is `live`, so draft must be asked for. |
| `live` | active | `deprecated`, `superseded` | Full EP participation. |
| `deprecated` | terminal | *(none)* | **Ended, and nothing replaced it.** `archived` is accepted on write as a synonym and stored as this word. |
| `superseded` | terminal | *(none)* | **Ended because something replaced it** — the successor is named. Structural replacement via the CORRECTS edge + restatement-scoped edge disposition; supersession also sets the legacy `outdated` flag. |

> **`retracted`, `outdated` and `archived` are read-side legacy**, not statuses: in this model no verb produces them, while every reader still treats them as ended over stored rows. ⚠️ The code is not yet aligned: `retract_point` **still writes `retracted`** today — a stated residual, not a description of the model. The `outdated` boolean likewise remains a second, flag-based dead marker that readers — including EP's currency predicate — must continue to honour.
>
> **`challenged` is NOT a state** — it is a DERIVED condition emerging from the presence of a NAND operator edge on a live point, queryable as such:
>
> ```cypher
> MATCH (p:Point {status:'live'})<-[:NAND]-(:Point {is_operator:true}) RETURN p
> ```
>
> **Tombstone contract:** retracted points stay in the graph. Default query surfaces exclude them; an explicit `include_retracted=True` or `status='retracted'` filter surfaces them. `delete_point` hard-deletes (no tombstone).
>
> **A terminal claim's temporal record is immutable.** Once a claim reaches a terminal status, its valid-time window (`validFrom`, `validTo` and their precision markers), its transaction-time expiry (`expiredAt`), and its occurrence anchor (`when`) no longer change. Content and metadata stay revisable: a revision is a newer assertion of the same identity, not a restatement of when the claim held. **Consequence:** a stored inverted window on a terminal claim cannot be corrected — it is reported, not repaired.
>
> **Parity decision:** SDK + EventAPI + CLI share a single status vocabulary (`POINT_STATUS_VALUES`). A no-status `create_point` is `live` and an explicit `draft` is honoured and never auto-promoted; EventAPI births `draft` as its own journal-composer posture, deliberately not SDK parity; CLI backfill promotes NULL-status legacy points to `live` (migration-only, not a drift). The `:GraphEvent` label is RESERVED for the change-log stream (`{seq, ts, type, payload, event_id}`, zero relationships — graph islands) — distinct from the `:Event` ontology entity with `eventId`.

---

## §6. Subclass Model

Packs and governed runtime leaves declare type hierarchies as SKOS `BROADER` edges inside `ontology.concepts` (§9):

```yaml
ontology:
  extends: core
  concepts:
    - slug: dev:epic
      scheme: core:objectTypes
      schemeRole: kind
      prefLabel: Epic
      broader: [core:Project]
    - slug: dev:issue
      scheme: core:objectTypes
      schemeRole: kind
      prefLabel: Issue
      broader: [core:WorkItem]
      exactMatch: [pm:issue]
```

Membership/inheritance walks `BROADER` **upward** (`expand_kind("dev:issue")` includes `core:WorkItem` and `core:Object`), while read filters expand **downward only** (`narrower*` plus symmetric `EXACT_MATCH` — a query for `dev:issue` matches `dev:issue` and `pm:issue`, never sibling `pm:card` or parent `core:WorkItem`). Top-level pack document genres remain rootless in `core:documentGenres` (`broader: []`) while subtype genres (such as `dev:deployRunbook` → `dev:runbook`, or `core:spec` / `core:research` / `core:brief` children) anchor via explicit `BROADER`.

**Core subclasses (no pack needed):**

| Parent | Core subclasses |
|--------|-----------------|
| Object | Project, WorkItem, Problem, tag, user, skill, tool, workflow, agreement, standard, other, strategy, plan, goal, target, indicator, outcome, rule |
| Document | **Not a subclass** — a document is a `:Source` (§4.4). Its vocabulary is the `documentKind` genre axis over `sourceKind: document` (§5) |
| Subject | organization, team, role, legalPerson, naturalPerson, agent |

> **SKOS core scheme extensions beyond the core subclass table:** `core:objectTypes` also includes `core:budget` under `core:Object` and `core:risk` (`broader: core:Object`, carrying `dev:risk` as read alias). **Composable Domain Packs attach through Core SKOS `broader` interfaces** (aligned with Semantic Arts `gist`, Palantir Interfaces, ArchiMate, and OntoUML Relators; §12): `finance:revenueStream` (`broader: core:Object`, wired `measuredBy -> core:indicator` and `hasTarget -> core:target`), `gtm:deal` (`broader: core:agreement`, a Relator binding Customer + Organization + Product + Commitments), and `gtm:icp` (`broader: product-strategy:customerSegment`). `core:documentGenres` defines anchored genre sub-trees (`core:research`, `core:brief`, `core:spec`) alongside standalone document genres. `core:sourceTypes` includes canonical source kinds plus credibility-tier concepts `core:T0`..`core:T4` carrying `behavior.credibilityTier`. No Object subclass has its own metadata table — they inherit Object fields verbatim; a document's fields are a source's fields (§4.6).

---

## §7. Equivalence Model

**Kind identity rule (`#15664`, owner ruling 2026-12-09):** Two kinds declared by different packs are the **same concept** or **different concepts** by their **definitions**, not their names:

- **Same definition → collapse into one kind.** One name survives; the other becomes an alias / `equivalentTo` folded out of the extractor menu so the model is never asked to choose between two names for one thing.
- **Different definitions → keep both, even when bare names match.** A shared bare name is not evidence of a shared concept — packs stay self-sufficient and the definitions carry the distinction (for example, `dev:issue` *"A tracked unit of work"* vs `pm:issue` *"A tracked work item (GitHub Issue, Linear issue, Asana task)"* stay separate in the menu).

Packs declare cross-pack or cross-scheme concept identity via SKOS `exactMatch` inside `ontology.concepts` (legacy spellings moved across namespaces live in `altLabels` on the successor Concept, e.g., `dev:requirement` on `product-strategy:requirement` and `product-strategy:architecture`/`architecture` on `product-strategy:component`):

```yaml
- slug: dev:issue
  scheme: core:objectTypes
  schemeRole: kind
  exactMatch: [pm:issue]
```

`EXACT_MATCH` is bidirectional: querying `dev:issue` also returns `pm:issue`, and vice versa. `RELATED` (e.g., `marketing:audience` ↔ `product-strategy:customerSegment`, `core:rule` ↔ `core:standard`) is purely associative and never widens read filters or inheritance.

---

## §8. Semantic-Epistemic Edge Model

A relationship operates on **three layers** — **mechanism + direction** (how it acts, and which way it runs), **semantics** (the meaning vocabulary), and **predicate + tags** (the specific verb, plus optional free data). It carries an operator **only when it needs one**.

### The three epistemic mechanisms — support, attack, coherence

Every epistemic relation between two beliefs uses one of three closed mechanisms: **support** (`IMPL`), **attack** (`NAND`), and **dependency / coherence** (`coherence`).

| Mechanism | Asserts | Belief behaviour | One-way (`->` / `<-`) | Two-way (`<->`) |
|---|---|---|---|---|
| **support** (`IMPL`) | this is evidence for that | **Lifts only.** Any supporter above `0%` lifts its target (stronger supporters lift more); weakening or disproving a supporter only removes its lift and **never lowers** the target below its baseline. | A supports B | A and B independently reinforce each other |
| **attack** (`NAND`) | this counts against that | **Lowers only.** Exact symmetric dual of support: any attacker above `0%` lowers its target (stronger attackers lower more); disproving an attacker removes its penalty and **never lifts** the target. Equal support and attack cancel cleanly. | A refutes B | Mutually exclusive (choice sets) |
| **coherence** (dependency) | this relies on / shares a fate with that | **Neutral at default `50%`** (no penalty for un-attacked dependencies). One-way prerequisite/part pulls the dependent **down** when weakened below `50%` and does not inflate at `≥50%`. Two-way mutual dependency converges neutrally from `50% ↔ 50%` (higher lifts, lower dampens). | Requirement → dependent (`serves`, `dependsOn`, `hasPart`) | Mutually dependent (shared fate) |

**Direction is the sole flow axis:** `->` flows from source to target, `<-` from target to source, `<->` both ways, and `-` carries no belief transfer. For one-way `coherence`, direction selects which end is the requirement (`->` = first input required for second — the direction of `Provider serves Consumer`; `<-` = second input required for first — the direction of `A dependsOn B` and `Whole hasPart Part`).

**Pair coexistence:** Support (`IMPL`) and Attack (`NAND`) on the exact same pair are mutually contradictory and **refused**. Support and Dependency (`coherence`) are orthogonal dimensions and **may coexist on the same pair**, each independently carrying its own relevance modifiers (for example, a key deal can both support a revenue goal and act as a dependency whose downside risk is modified separately).

**Mutual exclusion at scale:** A `mutuallyExclusive` choice set reduces to mutual `NAND` for two options and scales fairly across larger sets so adding unargued filler options cannot crush a clearly supported winner below `50%`, while disproven (`0%`) options exert zero drag.

### Reification rule — when an edge gets an operator

**An edge carries an operator iff it needs a relevance modifier, or is an epistemic relation (`IMPL`/`NAND`/`coherence`) between epistemic nodes (any of `:Point`, `:Subject`, `:Object`, `:Event`).** The operator node itself is always a `:Point {is_operator:true}`; its children/targets may carry any of the four labels. All other edges stay plain and carry confidence as an edge attribute.

| Edge | Operator? | Confidence |
|---|---|---|
| Support / attack / dependency (`IMPL`/`NAND`/`coherence`) between epistemic nodes | **Yes** | EP over the operator edge |
| Any edge carrying a relevance modifier (+/− bearing) | **Yes** — relevance modifiers attach to the operator | EP over the operator edge |
| Structural edge without relevance modifier (about\*, performs/produces/access, memberOf/ownedBy, provenance) | **No** — plain edge | confidence edge attribute |
| `related` — the neutral association edge (§3.9) | **No** — plain edge | **none** — evidence-free by construction; no belief path may read it |
| `tests` (§3.2) | **No** — plain edge | **none** — no effect on belief or source trust. Record any support or refutation separately, from the finding to the statement. |
| SKOS taxonomy edges (`HAS_KIND`, `HAS_GENRE`, `TAGGED`, `BROADER`, `RELATED`, `EXACT_MATCH`) | **No** — taxonomy edge | **none** — strictly EP-inert; classification and topic topology never emit or absorb belief confidence |

**Neutral vs structural:** the plain-structural row permits a `confidence` attribute; for `related` that attribute is **not a weight** — the property may exist, and no confidence path reads it — because its neutrality is the point. `extractedFrom` is structural and **does** carry weight, via the Beta prior set on source inheritance. A predicate is neutral only when no read path traverses it.

- **Operator-less propagation:** an IMPL/NAND edge may be direct between any two plain epistemic nodes (no operator); EP propagates over it the same way.
- **Direction:** four values, **recorded on the write** — `->`, `<-`, `<->`, `-` — on the operator node when present, else on the edge. EP reads the operator first, falling back to the edge.
- **Direction comes from semantics.** Each semantics value carries a direction and the authoring path resolves and records it; a caller supplies the meaning and need not state a direction. The recorded direction is authoritative, with the basis recorded on the operator (`explicit` / `semantics` / `default`).
- **Lazy promotion:** a plain edge gains an operator only when a relevance modifier becomes needed.

Operator-mediated case (support/attack/dependency, with relevance modifier anchor):

```text
Semantic:   (Feature) ──[addresses]──→ (CustomerNeed)    ← operator.label
Epistemic:        ↑ IMPL, confidence: 0.85               ← EP propagation
Operator:      (op-123)                                   ← relevance modifier anchor
```

| Layer | Where | What |
|-------|-------|------|
| **Mechanism + direction** | operator (`IMPL`/`NAND`/`coherence`) + the recorded direction | How it acts, and which way it runs: `->` `<-` `<->` `-` |
| **Semantics** | `semantics` field | The meaning: `addresses`, `supports`, `mutuallySupportive`, `mutuallyExclusive`, `refutes`, `causes`, `produces`, `hasPart`, `dependsOn`, `transacts`, `related`, `ownedBy`, `managedBy`, `authoredBy`, `participatesIn`, `realises`, `serves`, `access` |
| **Predicate + tags** | `operator.label` | The specific verb: `fixes`, `implements`, `deploysTo`, `bearsOn`… plus an optional free tag/note |
| Epistemic | operator / epistemic edges | Confidence via EP (0-1 continuum) |
| Operator | Point (`is_operator:true`) | Relevance modifier target |

### The semantics vocabulary (Layer 2)

**Core is canonical, and a pack aligns to it.** The vocabulary is closed: a declaration outside it is a typo, not a new meaning, and validation warns, naming the valid alternatives. The value is chosen by the **co-variance test** — *does the relationship make the two ends' confidence move together?* — and the answer is the direction the relation records.

| Semantics | Mechanism | Direction | Meaning |
|-----------|-----------|-----------|---------|
| `addresses` | IMPL | `->` | Aimed at / applies to — scope. A one-way link carries weak confidence: a pull request existing that addresses a bug is weak evidence the bug is real. |
| `supports` | IMPL | `->` | Positive evidence, one way. |
| `refutes` | NAND | `->` | Negative evidence, one way — the directed attack: the attacker's truth penalizes the target, with no back-pressure. |
| `mutuallySupportive` | IMPL | `<->` | Each end reinforces the other. |
| `mutuallyExclusive` | NAND | `<->` | They rule each other out — a mutual restatement. |
| `hasPart` | `coherence` | `<-` | Composition and organisational membership — the whole/group contains its part/member (`Whole/Group hasPart Part/Member`). Narrative `memberOf` (`member -> group`, endpoints reversed) and `hasMember` (`group -> member`) normalise onto `hasPart` (§3.6). Neutral when parts sit at default `50%` or above (never inflates the whole); pulls the whole down when a part is weakened below `50%`. |
| `causes` | IMPL | `->` | *A brought B about* — **untyped, any kind to any kind**. ⛔ Not the same assertion as `produces`: W3C PROV states that generation does **not** assert a general causal relation. `causes` is the Layer-3-preferred spelling for a happening → the artifact it created, aligned to `schema:result` / `prov:wasGeneratedBy` (§3.8's structural Event→Object `produces` is a separate layer and does not conflict). |
| `produces` | IMPL | `<-` | **Production, entity → entity** — *the TARGET brought the source into existence.* Direction `<-` because the declared edge is `asset → program` while production runs producer → product. ⛔ Not a rename of `causes`: a produced thing may be unrelated to the producer causally, and a cause need not produce anything. |
| `dependsOn` | `coherence` | `<-` | **Prerequisite** — *the target must exist, or must have happened, for this to work* (`A dependsOn B`). Not a generic "needs": provision is `serves` and use is `access`, and this one is requirement. Neutral when the prerequisite sits at default `50%` or above; pulls the dependent down when the prerequisite is weakened below `50%`. |
| `transacts` | — | `-` | A trade or exchange — association only; no confidence either way. |
| `related` | — | `-` | The deliberately ambiguous generic association, kept rare. **OVERRIDES:** the common practice of typing every association — a deliberate owner ruling; no belief path reads it. |
| `ownedBy` / `managedBy` | — | `->` | The core structural rows (§3.6) a pack may name as a relation's meaning. ⚠️ `ownedBy`'s `->` is only the DEFAULT: with its target left open a declaration carries the sense per edge. |
| `authoredBy` | — | `->` | **Authorship** — the target (Subject) authored or created the source entity or claim (`Entity -> Subject`, §3.5–§3.6). Structural, mechanism-free. |
| `participatesIn` | — | `->` | **Event participation** — the source (Subject) takes part in the target (Event) (`Subject -> Event`, §3.6). Structural, mechanism-free. |
| `realises` | — | `->` | **Realisation** — a concrete thing → the capability/requirement it EMBODIES. ⛔ Not `produces` (that makes the target an output) and not `addresses` (too weak): the capability OUTLIVES the thing that implements it. |
| `serves` | `coherence` | `->` | **Provision, ACTIVE → ACTIVE** — one doer PROVIDES something to another. Neutral when the provider sits at default `50%` or above; pulls the consumer down when the provider is weakened below `50%` (matching `dependsOn`'s `coherence` `<-`). ⛔ **DIRECTION IS PINNED: the edge is `provider -> consumer`, one edge.** The consumer's dependency is IMPLIED and never written — *"Y serves X"* and *"X dependsOn Y"* are the SAME fact, so `dependsOn` must not be used as the inverse spelling; the write planner refuses a stated `dependsOn` that is the inverse of a stated `serves` over one pair. |
| `access` | — | `->` | **Use, ACTIVE → PASSIVE** — one doer READS or WRITES a thing, **and REQUIRES a qualifier**: `read` / `write` / `read-write`. The qualifier IS the point — it is the information `dependsOn` silently lost, and a read is a different fact from a write on the same pair. ⛔ An unqualified `access` is REFUSED, not written with a default. **Writable surfaces:** generic bare-edge doors (`link_entities`, `tortoise_create_edge`, onboarding seed surfaces) carry no qualifier slot and **refuse `access` outright**; qualified writes go through the relation record (extraction/narrative) or pack declarations. |

**`authoredBy`, `participatesIn`, `realises` and `access` are STRUCTURAL** — they say what a connection IS, not which way belief moves — so their Mechanism cell is `—` for the same reason `related`/`transacts`/`ownedBy`/`managedBy` are. That is a decision, not an omission: they describe the operating model (who authored, attended, embodies, or accesses what), and pricing them as evidence would make an org chart move beliefs (and keeping `realises` structural lets a standing capability outlive multiple swappable implementations without false per-edge drag). `serves` carries one-way `coherence` (`->`, neutral at `≥50%`, downside-only below `50%`), matching `dependsOn` (`coherence <-`) under the one-fact, one-edge rule. **Organisational membership (`#14936`, Owner Decision 1, 2026-12-16):** `memberOf` and `hasMember` align onto `hasPart` with defined direction (`group -[:hasPart]-> member`; `memberOf` reverses `member -> group`, `hasMember` keeps `group -> member`) so narrative extraction and relation planning write one canonical edge rather than splitting membership across synonyms. **The `access` qualifier vocabulary is CLOSED** — `read`, `write`, `read-write` — a second axis BESIDE the meaning, never merged into the predicate spelling; **a qualifier on a meaning that takes none is REFUSED rather than stored as decoration.** **Direction rule — one fact, one edge:** `"X dependsOn Y"` and `"Y serves X"` state the same reality from opposite ends; once both spellings exist, writing both counts the fact twice in retrieval AND in belief propagation. **`realises` vs `produces` (`#15674`, owner decision 2026-12-10):** `realises` runs concrete thing → the capability it embodies (`->`), while `produces` runs target→source (`<-`, the target brought the source into existence); `"A realises B"` and `"B produces A"` are ONE fact from opposite ends, so only `realises` is written (when a stated `produces` is the inverse spelling of a planned `realises`, the planner drops it and names the reason). `uses` is an alias of `access(read)`, never a second edge on the same pair (legacy `:uses` records replay as `:access` and a re-upserted Event retires its old `:uses` edge for the pair; a stored graph never replayed or re-captured keeps its old `:uses` edges — no destructive in-place migration in this change).

**Not adopted as core kinds (negative modeling boundaries):**

| Rejected concept | Canonical Tortoise representation |
|------------------|-----------------------------------|
| `constraint` | Split into `requirement` Object (the limit) and `standard` / `agreement` Object (the instrument behind it) |
| `principle` | Modeled under `rule` |
| `stakeholder` | `:Subject` plus concern `statement` Points linked via `addresses` |
| `driver`, `value`, `meaning`, `assessment` | Not adopted as core kinds (rationale & evidence in `ONTOLOGY-CHANGELOG.md` → *Layer-2 operating-model relations and `produces` restoration*) |

**A word that fails the layer test is a LABEL, not a meaning.** `funds` is the worked example: nothing in the machine changes behaviour because a relation is a funding relation, so it stays a Layer-3 predicate riding on an existing meaning, and it is deliberately not in this table. The movement of money is an **event**, not an edge.

**Same semantics + different predicates is correct.** `fixes`, `implements` and `deploysTo` all carry `addresses`; the **predicate** (Layer 3) keeps them distinct. Semantics is a **meaning** vocabulary, not a shape flag.

> **Direction is recorded on the write — four values: `->`, `<-`, `<->`, `-`.** It comes from the connection's semantics and the recorded value is authoritative. `-` means the connection exists and **no confidence transfers along it**, so direction and confidence-transfer are one axis. (The legacy `bidirectional` / `unidirectional` tokens remain accepted and readable aliases.)

A relation declaration may also carry **`nearMisses`** — the sibling predicates or semantics it is confused with, mirroring `kindDefs`. Each target resolves to a declared predicate or a semantics value.

### Pack Relation Declarations

```yaml
relations:
  - predicate: decomposesInto
    mechanism: coherence
    semantics: hasPart
    fromKind: dev:epic
    toKind: dev:issue
    nearMisses: [related]
```

> **`mechanism` on a pack relation is its CARRIAGE.** An epistemic pack relation with `fromKind`/`toKind` names `IMPL`, `NAND`, or `coherence` (`coherence` is carried via a mitigable operator node); epistemically neutral structural relations (`realises`, `ownedBy`, `related`, etc.) omit `mechanism`.

#### The goal-measurement spine (`measuredBy` / `hasTarget`) — declared, never free text

A goal's measurement surface is three core kinds and two **declared** predicates. The kinds are `goal`, `indicator` (§5) and `target`; the predicates are declared as pack relation declarations, because a predicate that is only prose is a label a lane invents.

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

⛔ **Never `measures`** — a name invented when a declared predicate could not be found — and **never `targets`** — `product-strategy` already declares it for product → customerSegment, so reusing it here would give one word two meanings.

**A target is linked to BOTH its goal and its indicator**, which is why `hasTarget` carries two rows. One indicator can feed more than one target and some indicators have none (SRE's *"one SLI can feed more than one SLO … two marks on the same ruler"*), so the indicator row is `one_to_many` and nothing requires a target to exist.

**`mechanism: IMPL` is the declaration's CARRIAGE, not a claim that a reading moves a goal's belief.** An epistemic pack relation with `fromKind`/`toKind` names `IMPL`, `NAND`, or `coherence`, so the mechanism here is the `op_type` a caller would pass to `create_operator` (neutral structural rows omit `mechanism`). What moves a goal's belief is the **derived judgement** (a `statement` Point with `claimClass: 'derived'` wired `IMPL` into the goal), and the reading→indicator edge needs no new predicate: `(Event)-[:aboutObject]->(Object)` already exists. **A reading therefore reaches a goal through the judgement, never through these definitional links.**

**`semantics: addresses`** is §8's weakest IMPL row, which is the honest reading: an indicator or target *existing* is weak evidence that the goal is a real commitment, while a reading carries no belief along the link.

**Where the declaration lives, and the residual.** The three rows are declared in `packs/dev/manifest.yaml` beside the commitment spine, because there is no `packs/core/manifest.yaml` and `dev` is already the home of the `core:goal` endpoint relations; `product-strategy` depends on `dev`, so every deployment that can hold a product goal reaches the predicates. ⚠️ **Stated residual:** a deployment carrying neither `dev` nor a pack that depends on it has the core `indicator` kind but not the declared predicates. Closing that needs a core-relations surface, which does not exist.

---

## §9. Expansion Pack Manifest Format

```yaml
namespace: dev
name: "Development"
version: "0.1.0"
tier: free
ontology:
  extends: core
  concepts:
    - slug: dev:epic
      scheme: core:objectTypes
      schemeRole: kind
      prefLabel: Epic
      definition: A large body of work decomposed into issues
      broader: [core:Project]
      behavior:
        nearMisses: [issue]
    - slug: dev:issue
      scheme: core:objectTypes
      schemeRole: kind
      prefLabel: Issue
      broader: [core:WorkItem]
      exactMatch: [pm:issue]
    - slug: dev:technicalDebt
      scheme: core:objectTypes
      schemeRole: kind
      prefLabel: Technical Debt
      broader: [core:Problem]
      behavior:
        storeAs: claim
    - slug: dev:architectureDoc
      scheme: core:documentGenres
      schemeRole: kind
      prefLabel: Architecture Doc
      broader: [core:spec]
  relations:
    - predicate: decomposesInto
      mechanism: IMPL
      semantics: hasPart
      fromKind: dev:epic
      toKind: dev:issue
      extractable: true
  chains:                       # business-logic paths
    - id: epicToCode
      steps: [epic, issue, code]
      enforcement: warn
  memory_granularity: 'Durable: the epic/issue state and the reasoning.
    Ephemeral: sprint mechanics, ticket logistics.'
extraction:                     # extraction activation + enforcement
  active: true
  sourceTypes: [conversation]
  enforcement:
    default: warn
    kinds:
      incident: retry
```

> `requirement` is declared once, by `product-strategy` (`product-strategy:requirement`, `broader: [core:Object]`), carrying `dev:requirement` in `altLabels` as a read-only legacy spelling alias — it is not a dev point kind. The epistemic claim about a requirement is a separate Point linked to it. Legacy pre-SKOS YAML keys (`objectKinds`, `subclassOf`, `equivalentTo`, `kindDefs`) remain parsed with a deprecation warning for backup/restore compatibility.

Packs are loaded via the pack registry at startup; their `ontology.concepts` extend the core SKOS Type Schemes (or pack Topic Schemes) and compile into deterministic `:Concept` IDs (`cpt_<sha256[:16]>`) and expansion indexes. The manifest is **declarative only — no code executes on load**; connector/tool entrypoints are code references that are allowlisted (starter packs) and rejected on hosted tenant uploads. Authoring guidance: `docs/EXPANSION_PACKS.md` (behavior) + `packs/_template/manifest.yaml` (machine-checkable schema).

---

## §10. Epistemic Recency Modulation

Evidence aging is **user-configurable with a light default** — NOT blunt time decay. Stable facts stay strong regardless of age. It interacts with sourceKind/credibility tier (T0 direct observation ages differently than T4 speculation). It never auto-deprecates old evidence.

The retained model is the validated `0.95^years` modulation, T0-exempt, keyed on `sourceDate` else `ingestedAt`, recomputed per EP run via provenance-marked inherited baselines (`baseline_source='inherited-from-source'`, per-point time gate). Per-field / per-sourceType decay curves are **deferred**; differentiated per-tier aging is an implied follow-up, and the extension point is the source-type registry's per-kind default/tier slot.

---

## §10.5 Cascading Invalidation (Claims 6–7 of the pending patent application)

When an evidence source's confidence changes, downstream propositions that depend on it through operator chains are **re-evaluated, not stored-flagged**. Invalidation is a *derived* cascade — consistent with the ontology's "`Object.status` is a cache of the event stream, never authoritative" doctrine (§2, §11):

```text
supersede_point / invalidate_point          (§3.1: mark old outdated:true,
                                            create (new)-[:CORRECTS]->(old))
   → mark affected dirty                    (dirty roots queued)
   → EP re-propagation                      (reverse BFS through IMPL|NAND, max_hops=2)
   → re-persist confidence to affected      (EP runs on dirty roots)
   → contested-claim detection at query     (active opposing conflict —
     time                                   distinguishing fresh ignorance
                                            from active debate; surfaced as
                                            ep.contested)
```

**Terminal posterior vacuity decay:** every terminalizing write (retract/supersede/invalidate/assess_source + the rebuild folds) decays the terminal claim to VACUITY — `confidence=0.5`, posterior `(1,1)` — atomically with the status/flag write, so an include-terminal surface never shows a frozen pre-terminal posterior. Decay is UNIFORM across restatement and correction (the old claim is terminal either way; the successor recomputes independently). `ep_alpha`/`ep_beta` are deliberately retained as prior history — there is NO unsupersede path that recovers the old claim's posterior, so the retained prior is the SOLE recovery vector. Every contested computation excludes terminal claims via the shared live predicate (`status ∈ {retracted, superseded, outdated, archived, deprecated}` OR `outdated=true`).

**Design decisions (recorded for the patent filing):**

| Question | Decision |
|----------|----------|
| Ontology concept vs implementation detail? | **Derived behavior**, documented here; no new stored entity |
| Dedicated edge type (DEPENDS_ON)? | **No** — reverse traversal of IMPL/NAND operators is sufficient; a stored DEPENDS_ON edge would duplicate structure and drift |
| Representation of "contested / potentially invalidated"? | **Active opposing conflict** — distinguishing fresh ignorance (unargued `50%`) from active debate (strong opposing arguments) — surfaced explicitly on retrieval and explanation (`why`) responses rather than firing false alarms on unargued claims. `outdated` is set only by an explicit terminalizing write (§4.7). |
| Terminal claims' posterior after terminalization? | **Decay to vacuity** (0.5, posterior (1,1)) at the terminalizing write + rebuild fold — never a frozen pre-terminal posterior |
| Interaction with CORRECTS? | CORRECTS is the *structural* replacement; cascading invalidation is the *belief-level* consequence — both fire from the same write |

Direction-aware EP is the prerequisite that makes reverse traversal well-defined: the affected-claim walk follows the recorded direction (`->`, `<-`, `<->` or `-`), which the connection's semantics determines.

---

## §11. Reputation (derived, not stored)

`compute_reputation(subject_id)` is a query-time primitive:

```text
subject -[:performs]-> events → outcome operators (Event→Point IMPL/NAND)
  → aggregate success/failure, optionally weighted by recency
  → return reputation score
```

- Not stored (would go stale).
- Bridges procedural history to epistemic belief: "how much weight should this agent's claim carry?"
- **Derived values may be CACHED, never authoritative:** Source `reliability` is a write-through projection of the query-time derivation (recomputed on write events, consistency-checked on read, stamped with `reliability_derived_at`) — the derivation is the truth, the cache is a performance artifact.

---

## §12. Relationship to Standards

| Standard | Alignment |
|----------|-----------|
| **PROV-O** | Subject→Agent, Event→Activity, Object→Entity. `uses` (alias of `access(read)`) = prov:used (direction-identical), `produces`=prov:wasGeneratedBy inverse, `wasDerivedFrom`=prov:wasDerivedFrom, `performs`=inverse of prov:wasAssociatedWith (PROV names Activity→Agent accountability; we name the Agent→Activity doing verb). **Temporal:** the valid-time window (`validFrom`/`validTo`) ≈ `prov:generatedAtTime`/`prov:invalidatedAtTime`; transaction time (`createdAt`/`expiredAt`, Source `ingestedAt`, Event `capturedAt`) is the graph-write clock — a record-reification clock, not a PROV time property. |
| **Schema.org** | Event with startTime/endTime. Action pattern: `performs`=schema:agent inverse, `produces`=schema:result, `uses`=schema:instrument (mechanisms) / schema:input. |
| **BIBO** | `documentKind` genre vocabulary (an axis over `sourceKind: document`, not an Object subclass). |
| **OWL-Time** | Event is the temporal entity (`startedAt`/`endedAt` = the valid-time alias, §4.7). Non-event validity windows (`validFrom`/`validTo`) are intervals on the same axis. A `product-strategy:planningCycle` is a `ProperInterval`-like planning container in a Domain Pack (aligned with DOLCE DnS `Plan`/`Situation`, `gist:TimeInterval`, BFO temporal regions); boundary semantics remain owned by #7818. Transaction time is the record clock, not an OWL-Time interval. |
| **OMG BMM / SBVR / W3C ODRL / LegalRuleML / Palantir Foundry / SHACL / ASPIC+** | Governance `enforcement` (`"hard"` vs. `"soft"`) on `core:rule`, `core:standard`, `core:agreement`, and `product-strategy:requirement`: BMM Business Policy vs. Rule, SBVR Enforcement Levels, ODRL `Prohibition`/`Duty`, LegalRuleML, Foundry Submission Criteria, SHACL validation constraints, and ASPIC+ strict vs. defeasible rules. A deterministic pre-ranking feasibility gate disqualifies hard-constraint violations before probabilistic ranking and surfaces `infeasible` / `violated_constraints` transparently; waivers are reversible `decision` + `approvedBy` records (§5). |
| **Semantic Arts `gist` / Palantir Interfaces / ArchiMate / OntoUML / OMG Commons (FIBO)** | Lean Core + composable Domain Packs + Party-Role abstraction boundary: pack kinds extend Core via SKOS `broader` interfaces (`finance:revenueStream` → `core:Object` with `measuredBy -> core:indicator` and `hasTarget -> core:target`; `gtm:deal` → `core:agreement` as a Relator; `gtm:icp` → `product-strategy:customerSegment`), while rigid party identity (`naturalPerson`, `organization`) stays separate from commercial/operational roles (`customer`, `role`) and bulk end-user rows remain in external Systems of Record mapped via `externalIds` / `:Source` / `core:indicator` (§5, §6). |
| **Bi-temporal (Graphiti/Zep)** | Two orthogonal axes — **valid time** (`validFrom`/`validTo`) and **transaction time** (`createdAt`/`expiredAt`) — plus supersession as a third, separate fact (`supersededAt` on Object and Subject; `status='superseded'` on Point). Window contiguity on supersession is the Graphiti intent, conditional: `validTo` = the successor's `validFrom` when it carries one, else its `createdAt`, else `now`; invalidation stamps `validTo = now` (no successor ⇒ no contiguity) (§4.7). |
| **W3C SKOS** | `ConceptScheme` → `skos:ConceptScheme`, `Concept` → `skos:Concept` (`prefLabel`, `altLabels`, `definition`, `scopeNote`), `BROADER` → `skos:broader`, `RELATED` → `skos:related`, `EXACT_MATCH` → `skos:exactMatch`, `HAS_KIND`/`TAGGED` → entity-to-concept classification and subject indexing (`schemeRole`: `kind` \| `topic`), strictly EP-inert (§4.9, §6, §7). |
| **RDF-star** | Operators are reified edges with metadata (label + confidence) — RDF-star-like reification for epistemic edges. |

---

*Note: Tortoise's epistemic layer and Expectation Propagation (EP) mechanism are patent pending (patent application filed).*
