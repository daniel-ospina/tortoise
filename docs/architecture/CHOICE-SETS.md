---
title: "Choice sets — grammar, write path, and the end-to-end experience"
type: design
domain: epistemic
doc_status: draft
created: 2026-12-04
issue: 15195
ownedBy: organisation-design-team
aboutSubjects: organisation-design-team
aboutObjects: tortoise
---

# Choice sets

**Issue:** #15195 · **Related:** #15389 (deprecation cascade), #10183 (`docs/ax/ax-principles.md`).

**Build precondition.** Two surfaces change: a new `set` verb, and `graph_overview` gains a `choices` section plus the
enumerated `read` selector and its argument tuple (§7.1, §7.4) — **not** a set of optional flags. Both need the owner's approval and a `config/surface-manifest.yml` cut
(`CONTRIBUTING.md` — "The MCP tool surface and public SDK methods cannot grow by accident"). That is a gate on the
work, not on this document.

> **OVERRIDES:** `docs/epics/2026-11-05-5087-extractor-v4/06-pack-logic-decisions.md` **RET-1 / SEM-2** (approved
> `competesWith` as `feature → competitor` with `mutuallyExclusive`, "correct and safe") and
> `docs/drafts/2026-08-09-state-epistemic-separation.md:42` (`competesWith` is a plain structural fact). Competition is
> neither a fixed pair nor a plain fact — **it is a charged set**.
>
> **OVERRIDES (second):** ONTOLOGY §8's down-only rationale for composition ("a part being present must not inflate the
> whole") applied to **product ↔ feature**. Composition here is **two-way**.
>
> **OVERRIDES (third):** ONTOLOGY §3.6 calls `hasMember` the legacy spelling of `memberOf` (member→source). This design
> uses `hasMember` **source→member deliberately**, because the direction is what makes the source the set. Tidying it to
> `memberOf` would silently invert every set.

---

## 1. Summary

One primitive: a **set** — a source entity, its members, and a charge.

```text
(Tortoise)      ──[competesWith · NAND]──▶ {Primitive, Mem0, Zep}
(ProductA)      ──[hasPart      · IMPL]──▶ {vector recall, hybrid ranking}
(agent-memory)  ──[participants · none]──▶ {Tortoise, Primitive, Mem0}
(decision:q3)   ──[options      · NAND]──▶ {build, buy, partner}
(decision:q3)   ──[chosen       · none]──▶ {buy}
(Tortoise)      ──[partner      · none]──▶ {Acme}
```

Every case is one of those. **Membership is a journal; the membership edges are its carrier, never its reader** (§6) —
which is what makes a set editable, and what *would* let it answer "who was a competitor in March". ⚠️ That answer is
**not built here** (§8): the journal makes it possible, and no surface exposes it yet.

---

## 2. Why the old model failed — measured

```text
$ declared_mechanisms(label='competesWith')
[('NAND', "the pack relation 'competesWith' (product-strategy)")]
'opposes' -> SEMANTICS_TRANSITION -> 'mutuallyExclusive' -> direction '<->'
```

A declared mechanism **binds the write path**, so an agent stating `relation: "competesWith"` got a two-way exclusion
mechanically. The agent did not misjudge; the vocabulary said so.

| # | Defect |
|---|---|
| D1 | A fixed kind pair (`feature → competitor`) that nothing enforced and that did not describe the writes |
| D2 | No notation for a set: one sentence — *"all of these compete"* — needed **N²/2 edges written and kept consistent**. A writing and consistency problem, not a semantic one |
| D3 | The shipped agent docs taught it wrongly **and disagreed with each other** — one-way in `skills/how-to-use-tortoise/SKILL.md`, two-way in `website/apps/dashboard/public/skills/how-to-use-tortoise/SKILL.md` |
| D4 | `competitor` was named by exactly one relation — the wrong one |
| D5 | `opposes` used where canonical `mutuallyExclusive` exists |

**Kept:** competition *is* a two-way belief coupling. The mechanism was never the defect; the pair was.

---

## 3. The grammar

| Slot | Meaning |
|---|---|
| **source** | the entity that acts as the set: a product, an organisation, a market, or a decision event |
| **members** | the options. **The source is never a member** — a set about us lists the others |
| **charge** | `NAND` (they exclude each other) · `IMPL` (they support each other) · `none` (plain association) |
| **word** | the label, from a **closed three**: `mutuallyExclusive`, `hasPart`, `hasMember` — one per kind of belief (§3.1) |

### 3.1 The three words, and the older spellings that map onto them (2026-12-08)

The grammar is **three words, one per kind of belief** — the smallest set that is still complete:

| word | charge | what it says | ontology basis |
|---|---|---|---|
| `mutuallyExclusive` | `NAND` | they cannot both hold — **pick one**. A company's *rivals* and a decision's *alternatives* are the same relation; the **source** decides the reading | ONTOLOGY §8 Layer-2 `mutuallyExclusive` |
| `hasPart` | `IMPL` | the source is made of these — **composition, transitive** | `dcterms:hasPart`; BFO/Commons parthood |
| `hasMember` | `none` | these are **members** of the source — non-transitive, discrete elements. A market's *participants*, and the people/orgs who *collaborate* with it, are both this | OMG Commons, FIBO, schema.org, W3C ORG |

They arrive by **collapse**, not by addition — three of the four names the design started with were duplicating a
relation the ontology already has:

- `competesWith`, `options` → **synonyms of `mutuallyExclusive`**. They named one relation twice: a set whose members
  exclude each other. The write door normalises them and **echoes** the word it stored (`word_echo`), so no caller
  breaks and none is left guessing.
- `participants`, `partner` → **synonyms of `hasMember`**. A market's participants *are* its members, and "these
  collaborate with the source" is membership read as collaboration. `partner` staying a synonym is what keeps
  **co-opetition** expressible over one source (rival in one set, collaborator in another) — the case §6.5 exists for.
  When the *partnership itself* must be a thing (its own dates, terms, a name other systems reference), FIBO's shape is
  the answer: make the collaboration an entity and give it both parties as `hasMember`s.
- `chosen` → **not a word at all.** What a decision settled is its `selectedIn` **edges** (one per chosen option, any
  number, which is what makes a pool ordinary). The door refuses the word and names that call.

**An entity acts as a set by being the source of membership edges — that is the whole notation.** Deliberately not
added: an `isSet` flag (a second source of truth that can disagree with the journal), a `Set` kind (two identities for
one thing), or a **charge on every pair** of a set that has not earned it (the N²/2 clique).

What the shape gives for free: *"who is in X?"* → the live members whose membership edge has source X. *"which sets is
Y in?"* → every set whose live membership contains Y. *"how close are X and Y?"* → **the number of live sets whose membership contains both**, including sets we do not source.

**Two rules that carry the semantics:**

1. *A described relation does not assert itself.* The entity existing is not the claim; **the edge and its charge are**.
   So "there is a market" is never "these compete".
2. *Source and charge are not free.* The permitted combinations are closed:

| source | permitted charge · word |
|---|---|
| market | `none` · `hasMember` — **never charged**; markets carry no stored belief (§4) |
| product, organisation | `NAND` · `mutuallyExclusive`; `IMPL` · `hasPart`; `none` · `hasMember` |
| decision event | `NAND` · `mutuallyExclusive` (its alternatives, feature-vs-feature included) |

   A **feature-vs-feature** exclusion therefore sources at a **decision event — never at the product**, whose
   `(product, feature)` pair already carries `hasPart`. Concretely: `NAND` · `mutuallyExclusive` on a **product** source is
   refused when the members are **that product's own features** — the only case with a reason, since those pairs already
   carry `hasPart`. ⛔ That is the ONLY member-kind restriction; a member of any other kind (another product, an
   organisation) is permitted, and §7.6's `word not permitted for this source` row states this same single rule (member-kind cause).

---

## 4. What each charge stores

| charge | stored as | pack-declarable? |
|---|---|---|
| `NAND` | one **2-input** operator per (set, pair), `op_type=NAND`, `direction="<->"` | ✅ |
| `IMPL` | one **2-input** operator per (set, pair), `op_type=IMPL`, `direction="<->"` | ✅ |
| `none` | **membership edges only** — no operator, no mechanism | ✅ (`hasMember` is already a structural predicate) |
| ⛔ `coherence` | — | **not a charge of this design.** The engine has it; this grammar excludes it, so it is not in the served enum |

Because belief is written as **2-input operators**, every pair prices itself and **no n-ary star is ever created** — the
engine's star only appears when one operator carries more than two inputs, which this design never writes.

---

## 5. Worked cases

| Case | Source (acts as set) | Charge | Word |
|---|---|---|---|
| our competitors | our **source** — the product the caller names, or the seeded **organisation** anchor when none is named | `NAND` | `competesWith` |
| our collaborators | our product | `none` | `partner` |
| a product and its features | the product | `IMPL` | `hasPart` |
| a market and its participants | the market | `none` | `participants` |
| a decision's options | the decision event | `NAND` | `options` |
| what a decision settled | the decision event | `none` | `chosen` |
| feature vs feature | a decision event (never the product) | `NAND` | `competesWith` |
| company vs company | either company | `NAND` | `competesWith` |
| co-opetition | **two sets** over one source | `NAND` and `none` | `competesWith` + `partner` |

⛔ **A pool is not a choice set.** "Fund a pool of initiatives" approves several at once and excludes nothing; modelling
it as a set would assert an exclusion that is not there. It is a decision outcome recorded as `chosen` with **several**
members — which is legal: ratifying several is ordinary (#15195 retired the `two ratified options` refusal), and a pool has
no `NAND` `options` set at all.

**No `chooser` field and no `occasion` field.** A decision's subject is on the decision event; an arena's scope is the
market; what a choice is *for* is the set's word and its source. Nothing records a customer's choice.

---

## 6. The write path

⛔ **The set is NOT an operator.** An operator's inputs cannot be widened (its dedup matches arity) and a pair cannot
carry two mechanisms, so a set cannot be a growing operator. It is stored as **membership edges plus a journal**.

| Element | Stored as | Why |
|---|---|---|
| membership | `(source)-[:hasMember]->(member)` — **bare**, one edge per member | `create_edge` takes no properties, so the edge needs none; appending is adding one edge — **no arity to widen** |
| which set a membership belongs to | the journal record (`memberAdded` names the set's `setId`) | the edge cannot be tagged; the fold is the discriminator, so one source can hold a competitor set and a partner set over the same member |
| liveness | the journal fold — `memberRetired` | never an edge property; a rebuild cannot resurrect a retired member |
| set identity | a **minted `setId`** on every journal record; `(source, word)` is the lookup key | a minted id keeps two live sets on one source distinct and gives every record a stable subject; the **word is closed** (§3) and cannot change |
| charge | **`setCreated` only** | the word is closed (§3) and every word maps to one charge, so the charge never changes after creation |
| belief | one 2-input operator per (set, pair) on the **direct `_create_operator` door**, with `label` = **the set's word** | the label (a declared predicate) raises no `undeclared_relation` warning, and any non-null label defeats the ingest door's `o.label IS NULL` exact-hit, so a second set cannot silently reuse the first set's operator |
| **which operators belong to which set** | **the journal records them** — each write records the operator ids it created, keyed by `setId` | ⛔ NOT a property on the operator: `_create_operator` takes no properties, and nothing restores an out-of-band property after `rebuild_all`. Recording the ids in the journal is the only mapping that survives a rebuild *and* lets deletion be per set when two sets price the same pair |

### 6.1 Expansion

**A hard-deleted member folds as a retirement — in EVERY set it was in.** `delete_point` on a live member is not a
`memberRetired` record, so the fold would still call it live; and the `hasMember` edge carries no `setId`, so the only way
to find the member's sets is the fold, which yields **all** of them (one entity is routinely in ≥2 sets — §5's
co-opetition case puts Acme in a `NAND` set and a `partner` set). Therefore **deleting a member writes `memberRetired` for
every `setId` that has a live `memberAdded` for it, before the delete**, deletes **all** of those sets' incident pair
operators, re-records each `setId`'s surviving members' snapshots, and returns **ONE** receipt carrying the delete and
the summed counts — distinct mitigations counted once, exactly as the source door does. Reads intersect the fold with node
existence and count what they hid. Without this a delete leaves a live membership, a browse count that includes it, and
operator inputs that no longer exist.

**Deleting a SOURCE** — `delete_point` on an entity that sources **one or more** sets closes **every** one of them, because
§5's co-opetition case puts two sets (`NAND` + `none`) over one source. It deletes **all** of their operators — counted
once each, **with any distinct mitigations lost**, in the one delete receipt — and makes **each** set **non-resolvable** (`(source, word)` becomes free, exactly as a drained set is); `browse` stops
rendering it. There is no set-level retirement record. ⛔ **The source delete ALSO closes EVERY such `setId`'s fold**: it writes
`memberRetired` for **every live member of each `setId` whose `setCreated.source` is that entity**, before the
`DETACH DELETE`. That is a **fold close, not a
bucket** — the set is gone, so its members are hidden for no member-level reason and no §7.5 word applies, which is why
the read carries **no** hidden-member clause. It is also what makes the no-revival guarantee TRUE rather than merely
asserted: without it, a re-created source id would find those `memberAdded` rows still folding live — and closing only ONE
of two sets would leave the peer's rows folding, which is precisely the hole the plural door closes. ⛔ **The IDENTITY arm
below is a SECOND, independent guard, not a substitute** — it is per-SOURCE, so a re-created source that gains a *different*
set's edge would satisfy it; only the fold close is per-`setId`. So a `set=<id>` read of a deleted-source set **whose word matches the selector** returns §7.4's **bare** empty line
(`0 competitors`); a set of any other word is `unknown set or word`, per the word test running first. ⛔ **Resolvability is bound to the source's `hasMember` EDGES as much as to
the journal** — `delete_point` is a `DETACH DELETE`, so the source's outgoing `hasMember` edges die with it. **A set is resolvable iff BOTH arms hold**: **(a) IDENTITY** — its source node exists **and still carries at least one
`hasMember` edge**; **(b) LIVENESS** — the fold shows **≥1 live member** (§6.4). The arms catch each other's failure, and neither stands unaided. **(b) alone would make a SOURCE-DELETED or
partially-closed set look alive** — its fold rows are still live after the node is gone, which is exactly what (a) is for.
**(a) alone would make a DRAINED set look alive** — a peer set on the same source still carries `hasMember` edges, so the
edge test alone cannot tell a drained id from a live peer — which is exactly what (b) is for. (a) also guards a **partial
close**: the fold close is written BEFORE the `DETACH DELETE` and is not atomic with it, so a delete interrupted between
the two — or a restore that recovers the node while losing the close's journal rows — leaves `memberAdded` rows folding
live with the source back, and a restored node that never re-gained a `hasMember` edge is not a live source. ⛔ **The bare `hasMember` edge SURVIVES a retirement and is never a LIVENESS
signal** — the fold decides liveness, the edge decides identity. **Mint-or-find's ambiguity test uses this same two-arm predicate.** ⛔ **Scope, so this is not read as an absolute**: when
the fold close LANDED (rows closed), a re-created source cannot collide with a newly minted set. A **partial** close that
lost those rows is excluded by arm (a) only UNTIL some write puts a `hasMember` edge at the source — from that point the
stale set passes both arms again and the collision IS reachable, which is exactly what §6.4's ambiguity refusal and §7.6's
`ambiguous set` exist to catch. The two sections name the same predicate and the same residual.

**A non-current source projects no pairs**: the set's operators are deleted and counted, while its memberships still render — the
`browse` line carries the source's own terminal word (`acme-memory (deprecated) | participants | none | 6 members | cs_7f2`), and
the members are NOT bucketed, because they themselves are current. Expansion is **the fold's projection and a DIFF**: it adds the pairs that are missing and deletes only the pairs the fold
no longer produces, so unchanged pairs and their mitigations survive any re-derivation (a promotion, a cascade, a direct deprecate).
⛔ **A charge cannot be changed in place.** Every word maps to exactly one charge (§3), so changing the charge means a
**different word** — and that is `retire` + `add` on the other set (what W5 already does), not a mutation of this one. For a charged set, one 2-input operator per pair. **The pair set is exact per
charge** — `source↔member` for every charged set, **plus `member↔member` for `NAND` only**. An `IMPL` set prices the
source against each member and never prices members against each other, so `hasPart` does not make features support
one another. A set of n live members therefore has `n + C(n,2)` couplings for `NAND`, and `n` for `IMPL`. It is **additive and owned per set** — each operator belongs to the set that
created it, so retiring a member deletes only that set's pairs. ⚠️ **Accepted cost:** two sets with the *same* charge
over the same pair price it twice. That is bounded, visible in the coupling count, and it is what keeps deletion scoped.

A member promoted from `draft` gets its pairs **at promotion**, because expansion re-derives on any currency change —
no second set write is needed. **The re-derivation hook is every transition that CHANGES a member's or a source's currency** — promote, deprecate,
invalidate, retract, archive and supersede — plus the #15389 cascade, which is one caller of that door. Wiring only the
literal doors would leave a `retract_point` member priced while every read hides it. The `set` verb does not *trigger* a
currency re-derivation; it **expands** the members it adds or merges **and deletes the pairs of the members it retires**, so a charged set is
never inert after its own write.

### 6.2 Retiring and merging

- **Retire a member** — a `memberRetired` record ends it in the fold, **and every SURVIVING member incident to a deleted
  pair re-records its snapshot** (never the retired member, whose `memberRetired` is final), so the union never names a
  deleted operator; the bare edge stays and is never consulted; that
  member's pair operators **for this set** are deleted. ⚠️ Deleting an operator loses the mitigation history attached to
  those pairs. The loss is scoped and the reply counts it.
- **The pre-flight gates CALLER writes** — `add` and `merge` — and it runs **before any journal record, edge or operator**,
  because the engine's own conflict check is set-blind (it scans every non-terminal operator **and** bare `IMPL`/`NAND`
  edge over the priced pair, this set's own included) and fires only at *create* time. The pre-flight is the engine's shared reader
  (`_mechanism_pair_conflicts` / `_mechanism_population`, the judgement `ingest` runs as Phase-1 validation), limited to **EVERY create-time refusal** — the reader's population (**operators AND `direct_edge` findings**, because the
  engine raises on a bare `IMPL`/`NAND` edge too) **plus the #2351 derived-over-asserted guard**, minus this set's own
  operators as identified by its journal-recorded ids — over exactly the pairs the write will create. ⛔ It is the
  COMPLETE set of raises: a new create-time refusal added later must be added here or the "nothing is touched" guarantee
  is false. On failure **nothing is touched**, and the third part is **the matching §7.6 state**: `pair already priced` (naming the
  set where the journal owns the operator), `pair carries a bare edge`, `derived over asserted`, or `kind pair not permitted`
  (the endpoints' kinds are not permitted for the set's word) — never a generic `pair already priced` for a bare-edge or #2351 cause.
- ⛔ **Expansion does NOT gate a currency write.** A promotion or a cascade has no caller and no reply to carry a third
  part, so expansion **skips** any pair the pre-flight would refuse — **any existing non-terminal operator whose PRICED PAIRS include this pair — `source→target` for a one-way write, every
pair for a bidirectional one — and whose mechanism differs, whatever wrote it; OR a bare `IMPL`/`NAND` edge of a different
type; OR a pair the #2351 derived-over-asserted guard would refuse** (an operator merely *touching* both endpoints is not a
conflict) — lets the currency write complete, and reports the skip
  in that write's own receipt as a **count plus the reason**. The #15389 preview counts skipped pairs beside the deleted
  ones. §9's `expansion on promotion` row asserts both halves.
- **Merge** — `retire` then `add`, in that order, in one receipt: the counts in §6.3 are retire-first (add-then-retire on the
  same 6→5 case would report 13 removed / 7 added). ⛔ **No journal transaction exists** — `_emit_event` writes one record
  per call. A re-run therefore emits the listed form with **every zero count omitted** (`added 1 · 5 couplings added · now 5 live · merging into product:acme-memory`),
  exactly as `N already present` is omitted when N is 0. ⛔ **A merge resolves its set ONCE at entry and carries that `setId` through BOTH halves**, so retiring every member
  inside the call does not drain it: the `add` half lands on the SAME `setId` (§6.4's drain rule applies to a set found
  drained at entry, never to one drained by its own call). A merge interrupted between records leaves the members retired
  and the merged entity absent, and **re-running it completes it**: `memberRetired` and `memberAdded` fold last-wins per
  `(setId, member)`, so a replay of either half is idempotent. ⛔ **The one exception is an interruption that is OBSERVED as a
  drain**: if the call died after the retire half and before any add, the set has zero live members, so re-running mints a
  **new** `setId` (§6.4) and the receipt is the create form — `set created · 1 member · nand · competesWith · N couplings added` —
  not a `merging into …` form. That is the only case where the re-run is not a replay.
- **The delete door** — operators have no retract path (`retract_point` refuses them), so `delete_point` is the only
  route. That is also what makes "mitigations lost" literal: the mitigation Points point at the operator id.
**Definition:** *mitigations lost* = the number of **distinct** mitigation Points reached by a `mitigated_by` edge **from**
one of the deleted operators — the shape is `(operator)-[:mitigated_by]->(mitigation)`, so the operator is the SOURCE.
Counted once per mitigation, so one damping two deleted operators counts once.

### 6.3 Replies — every string the WRITE path emits

> `set created · 3 members · nand · competesWith · 6 couplings added`
> `set reused · added 2 · 1 already present · 9 couplings added · now 5 live`  (3 live → 5 live, 6 → 15 couplings: 2 source↔member + 6 new↔existing + 1 new↔new)

⛔ **Clause ORDER, once:** `retired` · `added` · `N already present` · `N couplings removed` · `N couplings added` ·
`N mitigations lost` · `N pairs skipped (<reason>)` · `now N live` · the operation label — each clause omitted **whole**
when its count is zero. ⛔ **THE TWO MARKERS come FIRST, and they are markers, not operation labels**: `set created` and `set reused`. **`set
created`** carries the full create form (`set created · N member(s) · <charge> · <word> · [N couplings added]`). **`set
reused`** leads the form an **`add`** emits when it resolves to an EXISTING set (`set reused · added 2 · 1 already
present · 9 couplings added · now 5 live`). ⛔ **Which marker an `add` emits is pinned**: a write that MINTS a set emits
`set created`; one that resolves to an existing set emits `set reused`; a `merge` emits **no** marker **unless it MINTS** — then `set created`, with no label — otherwise its label is
`merging into <entity>`. The marker is what makes a first write legible from an append — the create-vs-reuse distinction
has no other signal. Every OTHER receipt follows the order above, **label last** — and the label is **mandatory** on every currency write and
every merge **except one that mints** (a skip-only write is a currency write and carries one; a non-minting merge's label
is `merging into <entity>`). `now N live` is emitted only when the live count CHANGED (so a write that only skips carries none).

⛔ **Which receipts carry an OPERATION LABEL — the closed list.** A label is carried by **every currency write** (including
a skip-only one) and **every merge** (`merging into <entity>`), always last — **except any merge that MINTS** — §6.4's rule: no `setCreated` record, **or** a set with no live members, whether that
came from a re-run's drain or was already drained at entry — which emits the create form (§6.2) and therefore carries
**no** label. **Receipts for the `set` verb's `add` /
`retire` carry NO operation label** — they are membership writes, not currency changes — and `sets unchanged` (a rename)
carries none. That is the whole partition for operation labels. **The two MARKERS are a separate axis**: `set created` and
`set reused` are emitted on a set write's FIRST field whatever operation label (if any) trails it — so
`set created · 3 members · nand · competesWith · 6 couplings added` and `set reused · added 1 · 4 couplings added · now 4
live` are both correct, and neither marker is ever moved to the end.

⛔ **A `draft` member is counted in `N members` but prices no pairs** until promoted, so `n + C(n,2)` counts only priced
members. ⛔ **Member counts are bare on the write path**: `retired 2`, `added 1`, `1 already present` — the noun `members` appears
only in `set created` (`set created · 3 members · …`). Read receipts carry their own forms (§7.4). ⛔ **One noun for couplings: `couplings`.** The clauses are `N already present`, `N couplings removed`, `N couplings added` and
`N mitigations lost`; no other spelling (`pair couplings`, `pairs added`) is emitted. **Every clause whose count is zero is
omitted WHOLE** — count and noun together, never the noun alone. So a `none`-set retirement is `retired 1 · now 4 live`,
and a NAND retirement losing no mitigations is `retired 1 · 5 couplings removed · now 4 live`.

**Which receipts carry `N couplings added`:** `set created` (the members it expanded), `set reused · added …`
(§6.1 expansion), a promotion and a merge. `retired` never carries `N couplings added` (it carries `removed` and, when any, `mitigations lost`). A create that expanded nothing (a `none`
set) carries neither.
> `retired 1 · 5 couplings removed · 2 mitigations lost · now 4 live` — a `NAND` set going 5 → 4 members
> (15 → 10 couplings)
> `set created · 1 member · none · partner` then `Acme is also in competesWith · 2 sets over it` — the co-opetition notice
> is **appended after** the write's own standard line, never instead of it. ⛔ **It fires on ANY write after which the
> member is in ≥2 live sets over that source** — `add` and `merge` included, not only creation
> `set created · 2 members · nand · competesWith · 3 couplings added` then §7.6's `member unresolved` for the third — a **partial** write: the
> resolved members land **and are expanded** (their couplings created and counted), and the reply names the one that did
> not
> `2 pairs skipped · already priced by Tortoise · competesWith (cs_7f2) · deprecating product:acme-memory` — expansion
> found a pair another set prices
> `1 pair skipped · carries a bare NAND edge · deprecating product:acme-memory` — expansion found a bare edge of the other
> mechanism
> `1 pair skipped · priced by operator pt_9a1 (no set) · promoting product:zep` — the conflicting operator belongs to no
> set, claim or not
> `1 pair skipped · a derived claim cannot be coupled to an asserted one (#2351) · superseding point:q_88` — the third
> refuse

⛔ **ONE stated carve-out to both rules above**: a `retire` that retires nothing emits **`retired 0` alone** — even
though zero, and even though `now N live` did not change — and appends `now 0 live` **only when the addressed set ends
drained** (`retired 0 · now 0 live`). Every other receipt obeys the omission and change rules.

⛔ **The COMBINED case — some names unresolved AND a pre-flight refusal firing — reports the refusal ALONE.** Resolution
runs first, so the unresolved names are known; the resolved set then runs every pre-flight refusal; if one fires, nothing
is written and the `member unresolved` lines are **suppressed** — one refusal, no receipt. The `member unresolved` lines
are part of a SUCCESSFUL partial write, never of a refused one.

⛔ **A write that resolves NO members writes NOTHING** — no `setCreated` row, no edge, no operator — and replies with the
§7.6 `member unresolved` lines for the names that failed, so a retry cannot litter the journal with drained sets.
⛔ **That exclusion covers `memberRetired` too, and the ORDER is why**: member resolution runs BEFORE both halves of a
write, so a `merge` that resolves no `members` writes **neither** its retire half **nor** its add half — it cannot drain
a set on its way to refusing. ⛔ An
**empty `members: []`** is a **schema usage error** (it names nothing to do), not a silent no-op.

⛔ **Two forms, both pinned.** Standalone: `N pairs skipped · <reason> · <label>` (singular `1 pair skipped`), the label last per the order note.
Combined: `<counts> · N pairs skipped (<reason>) · <label>`. The identifier sub-shape `<source> · <word> (<setId>)` nests inside the reason
in **both**. ⛔ **The skip form belongs to CURRENCY writes only.** `add` and `merge` never skip — the pre-flight refuses them and
nothing is touched (§6.2). So a skip is `<counts> · N pairs skipped (<reason>) · <label>` when combined with the counts on the same currency write,
and `N pairs skipped · <reason> · <label>` when standalone — exactly the two forms pinned above.
> `4 couplings removed · 1 mitigation lost · deprecating product:acme-memory` — a currency write's own receipt
> `5 couplings removed · 2 mitigations lost · deleting point:zep` — a hard-deleted **member**, ONE receipt carrying the
> delete and the **summed** counts of every set it was live in
> `15 couplings removed · deleting source:acme-memory` — a hard-deleted **source**, same shape
> `2 couplings added · 1 pair skipped (already priced by Tortoise · competesWith (cs_7f2)) · promoting product:zep` — a
> promotion, combined

⛔ **The identifier names the CONFLICTING set, and appears only when a set owns the conflicting mechanism** — written
`<source> · <word> (<setId>)`, in the standalone and the combined form alike. A bare edge and an operator owned by no set
are identifier-less by design; the two forms above are correct, not exceptions.
> `5 couplings added · promoting feature:hybrid-ranking` — a promotion. **A promotion only ever ADDS**: a `draft` member had
> no pairs, and a non-current source's pairs were already deleted by the transition that deactivated it — so §6.1's DIFF
> finds nothing to remove, and the receipt that carries BOTH counts is a currency write like deprecation, not a promotion
>
> `retired 2 · added 1 · 11 couplings removed · 5 couplings added · now 5 live · merging into product:acme-memory` — a merge
> of 6 into 5, every event in one receipt. **The COUPLING counts are actual pair operations**, never a net delta; the member counts are the
> members named.
> `retired 0` — a `retire` naming members already retired on a LIVE set (a retry of W5): nothing is written, and the
> carve-out above is why a zero count is emitted at all
> `retired 0 · now 0 live` — the same call addressed by `set` at a set whose `setCreated` record exists but which already
> has **zero live members**. It writes nothing and is NOT `unknown set or word` (that state means the **`set` id, or the write's
> `(source, word)` address** names no set of the kind asked for — see §7.1)
> `sets unchanged` — an entity rename

Nothing else emits text on the write path: a write **success** string not listed here is a defect in the implementation.
The three text surfaces are disjoint — **success receipts are here, refusals are §7.6, read receipts are §7.4** — which is
what makes the rule decidable.

### 6.4 Concurrency

**Record carrier:** journal records are `:GraphEvent` rows — the label `_emit_event` actually writes — carrying `setId`,
a `recordKind`, and the fields each kind needs. **`setCreated` carries `source`, `word` and `charge`**, so a set's
initial charge needs no second record, and a `none` set — which writes no operator, and therefore has no label to read —
is still resolvable by `(source, word)`. **`memberAdded` carries a SNAPSHOT of the operator ids attributable to that `(setId, member)`** — the complete current
set, not a delta — which is the mapping that survives a rebuild. **Expansion re-records the snapshot too**: every
expansion writes a fresh `memberAdded` for that `(setId, member)` carrying the full current id set, so last-wins replaces
snapshot with snapshot and is genuinely idempotent; a write that creates **zero** new pairs still re-records the unmodified
snapshot. ⛔ **The set's inventory is the UNION of those snapshots**, which is what §6.2's pre-flight subtracts — so
retiring a member deletes **every pair incident to it**, whichever member's expansion created it. (A `member↔member` pair
is attributed to both ends; the union is what makes the 5-member retirement's `5 removed` correct.) `recordKind` also tells a journal row apart from an epistemic event on
the same layer — no new node kind (§3 forbids a `Set` kind) — and the fold over them replaces any stored set property.

**Append door — three preconditions this design OWNS, because `_emit_event` silently drops a record otherwise:**

1. the three record kinds (**`setCreated`**, `memberAdded`, `memberRetired`) **join `_GRAPH_EVENT_TYPES`**, and each is
   written with `id=<setId>` so the JSONL replay half lands as well as the graph half. `_emit_event` writes the graph
   store only for a type in that closed frozenset, and the journal half only when an `id`/`point` is supplied — an
   unregistered kind is a **no-op**, as `session_link.py` records for `EntityLinked`.
2. **`setId` is part of the record's identity**, so a second set's `memberAdded` for the same `(source, member)` is a
   *distinct* record and cannot collapse into the first set's — which is what makes co-opetition (§6.5) survivable.

3. **A REPLAY ARM for the three kinds is a precondition, not a detail.** The two halves are separate registries:
   `_GRAPH_EVENT_TYPES` gates only the `:GraphEvent` store, while replay dispatches on the JSONL `type` and records an
   unknown type as `SHAPE_UNKNOWN_EVENT_TYPE` — which is fail-closed (R8), so **one set write would make
   `rebuild_all` / `restore` / `recover_from_log` RAISE**. And the graph half is no fallback: `:GraphEvent` rows are the
   one store a rebuild does **not** replay (it wipes every node), so after a successful rebuild all three kinds vanish
   while the `hasMember` edges and pair operators come back — every set reads empty, permanently. The replay arm is
   therefore the fold pass that re-writes the journal rows from the JSONL records.

⛔ **Journal-less SDKs** (embedded, or hosted without `TORTOISE_EVENT_LOG_BASE_DIR`): the graph rows **still land** —
`_emit_event` gates that half on `_GRAPH_EVENT_TYPES` alone, journal-independent — so a read in the same session would
work. But **nothing replays them**, so after the first rebuild every set reads empty (see precondition 3). That is why the
**`set` verb refuses** on such a build (§7.6, `journal unavailable`): a set whose membership cannot survive a rebuild is
not a set. (The `EntityLinked` note is not the analogy it looks like — that record passes no `id`, which is why it is a
no-op; this design requires `id=<setId>`.)

**Two fold rules, because the records are keyed differently:**

- **member records** (`memberAdded`, `memberRetired`) fold **per `(setId, member)`**, last record wins; a `memberAdded`
  **after** a `memberRetired` **resurrects** the member, so a mistaken retirement is recoverable.
- **set-level records** (`setCreated`) carry no member and fold **per `setId`** — it is the enumeration anchor, and the only record a `none` set has.

**Mint-or-find:** the lookup is a resolve-or-mint lock keyed on `(sourceId, word)` — the shape `entity_identity` already
uses — so two simultaneous appends cannot mint two sets. ⚠️ Stated residual: that lock is per-process, so a cross-process
race can still mint a duplicate; the duplicate is visible as two live sets sharing `(source, word)`. **Words are closed, so there is no rename**, and there is no set-level retirement record — so the repair is
**`retire` every member of the duplicate**, addressed by its `set` **with the member ids the ambiguity refusal printed** —
which is what makes it performable for a word that has no read selector (`partner`, `hasPart`, `chosen`) (`memberRetired` folds per `(setId, member)`, so it is
scoped even when two sets share `(source, word)`) — which by §6.2 deletes that set's pair operators as it goes.
**A set with zero live members stops counting as a set**: it no longer appears in `browse`, no longer makes
`(source, word)` ambiguous, and is therefore **not resolvable** — re-adding a member after a drain mints a **new**
`setId` and reports `set created`, leaving the drained id unreachable. That is what makes the repair terminate. **Mint-or-find REFUSES while two sets BOTH PASS §6.1's two-arm predicate for one `(source, word)`**, naming both ids —
it never picks one silently. ⛔ **A `setId` whose source carries no `hasMember` edge is therefore NOT one of the two**, so
the first `add` after a partial close MINTS (the stale id is not resolvable, and `browse` does not render it); only from
the next call — once that write has put an edge at the source — does a genuine ambiguity exist, and then **both ids are
visible in `browse` and so repairable**.

### 6.5 Why co-opetition is writable

A partner set carries **`none`**, so it writes membership edges and **no operators**. The competitor set's `NAND`
operators therefore never meet a second mechanism on the same pair. ⛔ A charged partner set is **not a permitted combination** (§3: `partner` carries `none`) — the grammar stops it before
any door is reached. (Had it been written as `IMPL` beside the competitor's `NAND`, §6.2's differing-mechanism pre-flight
would refuse it; the grammar exists so the refusal is never reached, and the engine is not the safety net.)

---

## 7. The end-to-end experience

### 7.1 The six surfaces

| # | Surface | This design's content |
|---|---|---|
| 1 | tool **description** | the `set` verb per operation and the read verb per selector — **written verbatim in Appendix B** |
| 2 | **parameter schema** | write: `operation` (**optional, DEFAULT `"add"`** — closed `["add","retire","merge"]`; the default is the additive arm, so an omitted operation can never retire anything), `word` (**required unless `set` is given**; the closed six — **write-only**, no read takes it), `source` (**optional** — **omitted ⇒ the seeded organisation anchor**; `anchor absent` when no anchor exists), `members` (array of entity references — id **or** name, resolved like every other entity reference), `retire` (array of ids — the members to retire, for `operation:"retire"` **and** `merge`), `set` (a `setId`, **optional** — **only on `retire`, and on the `competitors` / `participants` / `decision` reads** (never on `browse`); `add`/`merge` do not take it, because mint-or-find refuses while `(source, word)` is ambiguous). ⛔ **When `set` is present it is the ONLY addressing input**: `source` and `word` are ignored, **and so is the whole anchor path** — no anchor resolution, so `anchor absent` cannot fire, and `source unresolved` cannot fire even for a stale `source` that matches nothing. A `retire` carrying both resolves by `set` alone. ⛔ **`unknown set or word` = the caller-supplied `set` id names no set of the kind asked for** — either there is **no `setCreated` record**, or the record's **word is not the selector's**. A recorded id **of the right kind** that merely has no live member (drained, or its source gone) is NOT this state: a read returns the empty receipt and a `retire` returns `retired 0`. ⛔ **`retire` is the only write with no `set` that cannot mint** (its `set` is optional; `add` / `merge` mint by definition) — so for **`retire` with `set` absent** the `(source, word)` address applies the same rule: no `setCreated` record for it ⇒ `unknown set or word`; a record whose live members are all already retired ⇒ `retired 0`. **`add` and `merge` never reach either state**: they mint when no live set exists — `set created` — and otherwise an `add` emits `set reused` while a `merge` emits no marker and trails `merging into <entity>`. ⛔ **A `merge` finding no `setCreated` record — or one with no LIVE MEMBERS, including a set already drained by an earlier call — IS a create**: it emits the create form (`set created · N members · <charge> · <word> · [N couplings added]`) and, like a drain-observed re-run, carries **no** operation label. ⛔ **No `charge` argument** — every word maps to exactly one charge (§3), so the caller cannot supply a contradicting one. read: `section="choices"` plus `read` (**optional, DEFAULT `"browse"`** — "show me the choices" **is** the orientation question, so the omitted selector answers it rather than failing the call) over `["browse","competitors","participants","decision"]` with the argument tuple defined in §7.4 — **enumerated**, so a model reads the valid set rather than discovering it by failing. ⛔ **`source` is never schema-required EXCEPT on `participants`** (omitting it elsewhere resolves the seeded anchor) — it is **accepted and consulted only on calls that resolve an address by source**: the `add` / `merge` / `retire` writes and the `competitors` / `participants` reads (for `participants` that source is a **market**, never an anchor), and only when `set` is absent. ⛔ **`participants` is the exception: `source` is REQUIRED unless `set` is given**, because `participants` is written only at a **market** (§3) — the organisation anchor could never hold one, so an anchor default would guarantee `0 candidates · not competitors`. `browse` takes no `source`, and `decision` takes `decision`, never `source`. So `retire(set=<id>)` and `participants(set=<id>)` are accepted with `source` omitted — and so is `add(source-omitted)`, which resolves the anchor. ⛔ **`word` is a WRITE parameter only** — no read takes it, because a read derives the word from its selector — and on a write it too is required only without `set`. `set` on `add`, `merge` and `browse` is a **schema usage error** (the parameter is not accepted for those operations) — it emits **no refusal text** and is **not** one of §7.6's fifteen states |
| 3 | the **reply** | every shape in §6.3 (set writes · merge · rename · the expansion skip · a currency write's removal · a hard delete) and §7.4's read receipts. ⛔ In §7.3, the `mapped:` and claim-pair cells are **caller guidance** (no `set` operation produces them); that table's two **refusal** cells name §7.6's states and their third parts are **§7.6's text**, not a second spelling. The draft label (`… · draft · not yet published, no couplings`) and the `(<word> <count>, …)` bucket form are read receipts and live in §7.4/§7.5 |
| 4 | a **refusal** | fifteen states, §7.6 |
| 5 | the **extraction brief** | unchanged (§7.2) |
| 6 | **served skill docs** | the replacement text, in **every** locus that serves this skill — the four it ships from, plus the copy an installer writes onto a box — verbatim — Appendix A |

The read selector is an enumerated parameter — `read: ["browse", "competitors", "participants", "decision"]` — not a
set of optional arguments, because two of the reads are otherwise selected by the same `source` and would be
indistinguishable. **Omitting `read` is not an error: it defaults to `browse`** (pinned by
`test_the_choices_read_defaults_to_browse`) — browse is the only selector that takes no argument at all
(`competitors` also reads with `source` omitted, by resolving the anchor, so "no argument" is not what
singles browse out; taking none is). Argument tuples: `browse` (none) · `competitors` (`read`, **optional** `source`) · `participants`
(`read`, `source` = the market — **required unless `set` is given**) · `decision` (`read`, `decision` — **required unless `set` is given**). ⛔ **`competitors`, `participants` and `decision` each
accept the optional `set`; `browse` takes none** (it lists every set, so a set filter would return one line). **`competitors`
with `source` omitted resolves the seeded **organisation** anchor**; an **absent** or **ambiguous** anchor fires §7.6's first two states.
Supplying `source` bypasses the anchor.

### 7.2 Why the extractor is unchanged

It emits the pairs it already emits — *thing → market*. It writes no set and no charge, and the `competesWith` row that
bound a mechanism to its output is removed — asserted in §9's "mechanism removed" row. ⚠️ Scoped honestly: the extractor's schema still permits an `IMPL`/`NAND`
operator between two entities, so an **explicitly stated** exclusion in a document can still mint one claim pair. What is
gone is the automatic binding that turned a mention of a competitor into a two-way exclusion.

### 7.3 Mapping a statement into a set — a rule, per input shape

| Input shape | Source | Charge · word | Outcome |
|---|---|---|---|
| N things called competitors, with an anchor | the anchor | `NAND` · `competesWith` | `mapped: one set for <anchor>, N members` |
| "X is our partner" | our product | `none` · `partner` | `mapped: partner set for <our product>` |
| a decision's options | the decision event | `NAND` · `options` | `mapped: options of <decision>` |
| a claim pair ("A and B cannot both hold") | — | **not a set** — claims keep the pair form | `recorded as a claim pair; sets are for options` |
| two things, neither ours, with a **supplied** source that matched nothing | **refuse** | — | third part: §7.6 `source unresolved` |
| two features, sourced at the product | **refuse** — the pair already carries `hasPart` | — | third part: §7.6 `word not permitted for this source` (member-kind cause) |

`ax-principles` licenses normalising a **form**, never a **meaning**. The right-hand column describes what the caller
should say it did — it is not emitted text: the system's own receipts are §6.3's, and a mapping is the model's account of
its own write. When the
source is genuinely absent the write is refused, because inventing it would pick a meaning on the caller's behalf.
⛔ **Omission is not absence**: with `source` omitted the writer resolves the **seeded organisation anchor**, and the refusal is
`anchor absent` when none exists. `source unresolved` is a DIFFERENT input — a caller-supplied `source` that matched no
entity; the two never fire on the same call.

### 7.4 The reads

**A read whose SOURCE has no set is an empty receipt, not a refusal** (a caller-supplied `set=<id>` is governed by the
journal sentence below, not by this one): `0 competitors`, `options: 0 (nand) · chosen: none`,
`0 candidates · not competitors`. §7.6's `unknown set or word` means the **caller-supplied `set` id names no set of the kind asked for** — no `setCreated`
record, **or** a record whose word is not the selector's.
The discriminator is the **`setCreated` record**, never resolvability: an explicit `set=<id>` **with** a `setCreated`
record but no live member — a drained set — returns the empty receipt **even though** §6.4 says a drained set is not
resolvable. The empty receipt follows from the record's existence, never from the set being resolvable: a set that fails
either of §6.1's arms still answers `set=<id>` from the journal while `browse` omits it. An
**id with no record at all** fires `unknown set or word`.

**`read` is optional and defaults to `browse` when omitted** (pinned by `test_the_choices_read_defaults_to_browse`) — §7.1 states the default and this section holds the same rule, because the tuples below read as enumerated-only; an omitted selector is the case a caller actually hits, and it is not a usage error. Argument tuples: `browse` (none) · `competitors` (`read`, **optional** `source`, optional `set`) · `participants` (`read`, `source` = the market — **required unless `set` is given**, optional `set`) · `decision` (`read`, `decision`, optional `set`). ⛔ **`source` is required only when `set` is ABSENT — and for `participants` it is required whenever `set` is absent,
anchor or not.** The anchor-resolving selectors and writes (`competitors`, `add`, `merge`, `retire`) default to the seeded
organisation anchor; `participants` has **no** anchor default, because it is written only at a market. So
`participants(set=<id>)` needs no `source`, and the schema must not reject it for that omission. `participants` has **no anchor default**: with neither `set` nor `source` the call fails schema validation, because
`participants` is written only at a market (§3) and the organisation anchor could never hold one, and `decision` is **required unless `set` is given** — an empty call fails schema validation (a usage error, not one of
§7.6's fifteen states), so it emits no refusal text at all. ⛔ **The word test runs FIRST, before any emptiness check** — a mismatch is `unknown set or word` even when the set is
drained or its source gone. ⛔ **`decision` with `set` present resolves the decision event from that set's `setCreated.source`** and reads `chosen` at
that source, so the receipt always carries BOTH halves (`options: … · chosen: 2 — buy, build`); a supplied `decision`
argument is ignored, `set` being the only addressing input. ⛔ **A `set`-addressed read requires the set's word to BE the
selector's** — `competitors` ⇒ `competesWith`, `participants` ⇒ `participants`, `decision` ⇒ `options` — and a mismatch is
`unknown set or word` (the id exists but is not a set of the kind asked for). This is what stops `competitors(set=<participants
set>)` from returning `N competitors` and mislabelling candidates as rivals. ⛔ **A word with NO read selector**
(`partner`, `hasPart`, `chosen`) can therefore be addressed by **no** `set`-addressed read at all — there is no selector whose
word it matches. `browse` renders it (and prints its `setId`) while it is resolvable, and `retire` still addresses it
(the word test is a READ rule); once it is unresolvable, no read can name it, which is consistent with it being gone. **Optional `set` is what a read uses in the
`ambiguous set` state** — without it the read refuses with that state's third part. Receipts, verbatim:

> `agent memory | participants | none | 6 members | cs_11a` — one browse line per set
> (**source | word | charge | count | `setId`**)
> `acme-memory (deprecated) | participants | none | 6 members | cs_7f2` — a **non-current source**: the terminal word rides the
> source, and its members are counted, not bucketed (they are current)
> `Primitive · in participants (agent memory)` — one candidate line: `<member> · in <word> (<source>)`, naming the set that
> produced it
>
> `3 sets · 14 members across them` — browse
> `agent memory | participants | none | 6 members | cs_11a` — one browse line; the trailing `setId` is what makes `set`
> addressable at all
> `4 competitors` — the count line
> `Primitive · shares 1 set with us: participants (agent memory)` — one line per competitor, naming it and the shared set
> `Mem0 · shares 2 sets with us: participants (agent memory), participants (dev tools)` — the N>1 form, every shared set
> named, each as `<word> (<source>)`
> `Zep · shares 0 sets with us` — the zero form (W7)
> `2 ended (deprecated 1, retired 1)` — appended whenever a member was hidden by one of §7.5's RENDERED buckets — its seven
> words **or a terminal pipeline slot's stage id**
> `6 candidates · not competitors` — participants; the zero form is `0 candidates · not competitors`, keeping the
> discriminator that stops a candidate count being read as a competitor count
> `options: 3 (nand) · chosen: 1 — buy` — a decision with options; one line per option follows:
> `build · in options (cs_11a)` · `buy · in options (cs_11a)` · `partner · in options (cs_11a)` — the parenthetical is
> the **`setId`**. ⛔ **Three templates, and the parenthetical differs by which one you are looking at:** an **option line**
> carries the `setId` (it is answering about one addressed set); a **`participants` candidate line** carries the `source`
> (`Tortoise · in participants (dev tools)`); a **`competitors` shared-set list** carries the `source` too
> (`participants (agent memory)`) — because that list names EVERY shared set, so it cannot use an id the caller never asked
> for. ⛔ **`competitors` lines never take the `in <word>` template** — they always use `shares N set(s) with us: …`
> `options: 0 (nand) · chosen: 2 — buy, build` — a pooled decision: **no `options` set** (§5), so the read reports 0 of
them; the parenthetical is always the word's derived charge
> `no sets recorded · start one with set(operation="add", source=<your product>, members=[…], word="competesWith")` — an
> empty browse, which also names the call that starts a landscape

- **browse** — the sets recorded, one line each: **source | word | charge | count | `setId`**. ⛔ **The `setId` is printed
precisely so `set` is reachable** for the reads and for `retire`: without it the only way to learn an id would be a refusal
that demands one, so the capability would be unusable. An empty graph gets a receipt saying
  so and the call that starts a landscape.
- **competitors** — live members of our `competesWith` set other than us, each with the number of sets it shares with us,
  plus `2 ended (deprecated 1, retired 1)` when members were hidden **by one of §7.5's rendered buckets — its seven words or
a terminal slot's stage id**. Never silent. A
  member hidden because its SET's source is gone has no word and is not counted (§6.1) — that set is not resolvable at all,
  so only an explicit `set=<id>` can name it, and it answers with the bare empty line **only if the set's word is the
  selector's** — a set of any other word is `unknown set or word`, the word test running first (§6.1).
- **participants** — **candidates**, named as candidates and not as competitors, each with the edge that put it there.
- **decision** — its options with the charge, and **every** `chosen` member with a count — one for a pick-one decision,
  several for a pool, so a multi-`chosen` decision cannot read as a single winner.

### 7.5 Lifecycle

Reads use the **shipped currency predicate** (`live._live_only`) with `include_draft=True`, so a draft is returned for
labelling rather than hidden; the predicate's other axes still exclude every terminal state. It is not a status list
re-spelled here. The reply renders **five rules → seven words** (plus a stage id), because `(<word> <count>, …)` cannot render a bucket with no name: the five ending statuses render their own word (`retracted`, `superseded`, `outdated`, `archived`, `deprecated`);
| rule | word |
| the five ending statuses | each its own: `retracted`, `superseded`, `outdated`, `archived`, `deprecated` |
| the legacy `outdated` flag | `outdated` (via `live.terminal_row_marker`) |
| `isClosed` | `closed` |
| a terminal pipeline slot | that stage's own id |
| the journal's `memberRetired` | `retired` |

Example with a non-status bucket: `3 ended (deprecated 1, closed 1, retired 1)`. The draft label is literal and **composes with the count clause**:
`feature:hybrid-ranking · draft · not yet published, no couplings · shares 0 sets with us`.

### 7.6 Fifteen refusal states, each with its own third part

| state | what failed | do this |
|---|---|---|
| anchor **absent** | no organisation recorded | run the two-prompt onboarding seed |
| anchor **ambiguous** | two organisation anchors — distinguishable by name (`<a>`, `<b>`) or, when the names collide, only by id | say which is us — by name, or by id when the names are identical |
| graph **unreadable** | the graph could not be read (never reported as "no organisation") | retry; persistent = outage |
| **unknown set or word** | the caller-supplied `set` id — **or, for `retire` with `set` absent, its `(source, word)` address** (`add` / `merge` mint instead and never reach this state) — **names no set of the kind asked for**: either **no `setCreated` record**, or a record whose **word is not the selector's**. ⛔ A caller-supplied `word` never reaches this state: the list is **closed**, so an unknown word is a schema enum rejection | run `browse`, which prints each set's `setId`, and pass the one you want — or omit `set` to resolve by source |
| **member unresolved** | `<name>` matched 0 or 2+ entities | pass the id, or disambiguate; the other members still land and are expanded, and the reply names the one that did not — **unless a pre-flight refusal also fires, in which case the write is inert and the refusal alone is reported** (`member unresolved` lines suppressed) |
| **source unresolved** | a **caller-supplied** `source` matched no entity (omitting `source` is NOT this state — it resolves the organisation anchor). ⛔ **A call addressed by `set` never resolves `source`, so this state CANNOT fire on it** — a stale `source` beside a `set` is ignored, not refused | pass an entity id, omit `source` to use the seeded organisation anchor, or address the set with `set` |
| **source listed as a member** | a source cannot be its own member (self-pair) | drop it from the list |
| **kind pair not permitted** | `<pair>`'s endpoint kinds are not permitted for the set's word `<word>` — `<from kind>` → `<to kind>`: the same kind-pair gate `_create_operator` runs (#11656) | use a declared relation for these kinds when the refusal names one, record neutral membership with `word="hasMember"`, or use endpoints whose kinds match `<word>` |
| **market source charged** | a market carries no stored belief | record the market with `none`; to assert exclusion among its participants, source a `NAND` set at your product |
| **pair already priced** | `<pair>` already carries a **different** mechanism `<mechanism>` — in set `<source> · <word>` (`<setId>`) when the journal owns the operator, else **by operator `<opId>` (no set)** | when a set owns it: move the entity out of that set, or record it there; when no set owns it: delete that operator, or keep the claim and do not couple the pair |
| **pair carries a bare edge** | `<pair>` carries a bare `<IMPL\|NAND>` edge **of a different type** (written by `link_entities`, no set) | remove the direct edge first, **then** record the claim in a set if you still want it coupled |
| **ambiguous set** | two live sets share `(source, word)` — `<setId-a>`, `<setId-b>` | on a read or `retire`: pass `set=<setId>` — browse prints each set's id — to address one. ⛔ **On `add`/`merge` the refusal NAMES EACH CANDIDATE SET'S LIVE MEMBER IDS** (that is the only surface that can, for a word with no read selector), so the repair is `retire(set=<dupId>, retire=[<those ids>])` — `set` addresses it, the ids retire them, and the call terminates. `set` itself is not a parameter on `add`/`merge` (a schema usage error) |
| **derived over asserted** | one end of `<pair>` is a derived claim and the other an asserted one, on a flowing leg (#2351) | couple it to an object or an asserted claim instead — a derived claim cannot bear a set coupling |
| **word not permitted for this source** | `<word>` is not permitted for a `<source kind>` source (§3's closed table) — e.g. `options`/`chosen` on a product, `partner` on a market — **OR** the members are that product's own features, which the pair already prices as `hasPart` | for a source-kind mismatch: use a permitted word; for the member-kind case: source the comparison at the decision event |
| **journal unavailable** | this build cannot record the set's membership, so nothing could survive a rebuild | arm the event log (`TORTOISE_EVENT_LOG_BASE_DIR`) or use a hosted graph, then retry |

⛔ **`two ratified options` is RETIRED as a state (#15195).** The name is kept in the module so a reader searching for it finds
where it went: with selection held by `selectedIn` edges, ratifying several is the pool case and there is nothing to refuse.

⛔ **Precedence:** the **most specific** grammar state wins over a general one; every grammar state is judged **before**
member resolution, member resolution before the pre-flight, and the pre-flight before any write. ⛔ **So a grammar state
SUPPRESSES the `member unresolved` lines exactly as the pre-flight does** — the refusal is reported ALONE.

⛔ **`market source charged` vs `word not permitted`:** the first fires when the **word's derived charge is not `none`**
and the source is a market; the second covers the remaining closed-table mismatches (a `none`-charge word at a kind that
disallows it, or the member-kind case). The two never fire on one call.

⛔ **Omission is not absence.** `source` omitted resolves the **seeded organisation anchor** — `anchor absent` is the refusal when
none exists. `source unresolved` is a DIFFERENT input: a caller-supplied `source` that matched no entity. The two
never fire on the same call.

⛔ A pair already priced with the **same** mechanism is **written again**, not refused — §6.1's accepted double-price,
§9's `two sets, one pair`.

### 7.7 Workflows

Format: sees · verb · underneath · failure.

**W0 browse** — the sets with word, charge, member count; empty → receipt + starting call. No anchor needed.

**W1 record competitors** — *"Primitive, Mem0 and Zep are our competitors in agent memory."* → one `NAND` set for our **source** (the product the caller names, else the
seeded organisation anchor), three members, the market set named if given; receipt `set created · 3 members · nand · competesWith · 6 couplings added`. Fails per §7.6.

**W2 record collaborators** — *"Acme is our partner."* → a `none` set. If Acme is also a competitor, **two sets** and the
reply says so — it is the overlap nobody expects.

**W3 read competitors** — live members other than us, each with the shared-set count; hidden members counted. No anchor →
refusal, never a guess.

**W3b read a market** — candidates, labelled as candidates.

**W4 a decision** — create the decision event if absent; record `options` (`NAND`); record the outcome as `chosen`
(`none`, one or several). Two writes, two receipts: `set created · 3 members · nand · options · 6 couplings added`, then `set created · 1 member · none · chosen`.
**A pool records ONLY `chosen`** (`none`, several members) and **no `options` set** — that is what makes several `chosen`
legal (#15195 retired the `two ratified options` refusal).

**W5 correct the record** — *"They're a partner, not a competitor."* → **two writes**: `retire` on the competitor set
(receipt `retired 1 · 5 couplings removed · 2 mitigations lost · now 4 live`) **then** `add` on the partner set (receipt
`set created · 1 member · none · partner` — a `none` set adds no couplings, and a set with 0 live members is not
reusable, so this is a creation). A charge change is a different word, so it is never one write. *"Two rivals merged"* → retire both, add the merged entity; one
receipt listing all three events. *"The name changed"* → the entity is updated; receipt `sets unchanged`.

**W6 onboarding** — two prompts; anchors linked; all-or-nothing; a same-name collision is the `anchor ambiguous` refusal,
resolved by id (§7.6).

**W7 an incomplete statement** — *"Primitive is our competitor"* → one member, no market. Nothing left as a stub; the read
renders `shares 0 sets with us` (the zero form of §7.4's line).

**W8 append as they are discovered** — *"We also compete with Anthropic."* → `set reused · added 1 · 4 couplings added · now 4 live`; a re-add
says `1 already present`. This is the workflow the journal exists for.

---

## 8. Boundaries

### 8.0 One writer per concept — the adjacencies (2026-12-07 owner ruling)

Approving the door forced three neighbour questions, and each is settled the same way: **a concept
gets ONE writer, and the other doors refuse rather than silently half-write it.**

| Neighbour | What it used to do | Now |
|---|---|---|
| `tortoise_link_entities(relation="hasMember")` | minted a bare membership edge with **no journal record** — a set with edges, no identity, no couplings, invisible to `browse` | **REFUSED**, AX rule 2's three parts, naming this door. Membership has one writer |
| `tortoise_write_question(options=[…])` | records **IMPL support** edges decision→option (a star), plus evidence→chosen | **Unchanged, and named in this door's description.** It records *support*; a set records *pick-one belief*. They are different claims about the same options, so neither absorbs the other |
| `tortoise_search_knowledge` | searches Points | **Unchanged.** A set is journal rows + `hasMember` edges, so it is not a search row: the read is `section="choices"`, and `explore_connections` from a member is the second discovery path (`hasMember` is structural) |

⚠️ **The delete receipt remains the one open surface question.** `delete_knowledge` returns a
`bool`, so the couplings-removed/mitigations-lost counts §6.3 pins are published on
`sdk.last_choice_set_receipt` and logged, **not** returned over MCP. Putting them in the reply is a
shape change on an approved door and has not been approved; it is recorded here rather than
absorbed.

- **#15389** — deprecating or superseding a whole cascades to its parts, with its own preview. ⚠️ That cascade is **not**
belief-neutral for sets: when a member or a source stops being current, expansion re-derives and **deletes that set's
pair operators** (§6.1). The cascade's preview must therefore count the pair deletions it causes, using §6.2's rule.
- **Replaced, not merely removed:** the `competesWith` declared-mechanism row in
  `packs/product-strategy/manifest.yaml` (`mechanism: NAND`, `semantics: opposes`, `feature → competitor`). The two words that would otherwise be undeclared
  this design labels operators with — `competesWith` and `options` — keep a **declaration that binds no mechanism**: a row
  with `predicate`, `declarationOnly: true`, `declarationOnlyReason`, and **no `mechanism` key** (precedent: the shipped
  `pm:onBoard` row). ⛔ Dropping `mechanism` while keeping `fromKind` is NOT enough — `list_relations()` fills
  `mechanism: "IMPL"` for any row with `fromKind`, so the word would bind IMPL again and every `NAND` set write would
  carry a `mechanism_mismatch` warning (`warn-not-block`: it does not raise, it pollutes the reply). The row must carry
  **neither `mechanism` nor `fromKind`** — the `pm:onBoard` shape (`from`/`to`, `declarationOnly`,
  `declarationOnlyReason`). The row exists
  only so the word is *declared*; it must never bind.
- **Shipped background, not open work:** #14924 (how an incompatibility is *detected*) and #12067 (the closed mechanism
  set).
- **Not built here:** graded competition (nothing ranks or labels "close"/"indirect"); market-size arithmetic; **an as-of
  read** — the journal can answer "who was a competitor in March", and no surface exposes it.

---

## 9. Verification

| Surface | Layer | Must pass |
|---|---|---|
| set write | integration | N members in one call → N `hasMember` edges, N live members, and the charge the **word** derives |
| append | integration | a second call lands on the **same** set; the reply's count is the fold's count |
| re-add | integration | adds nothing; reply says `already present` |
| retire | integration | member leaves the live set; journal readable; **that set's** pairs deleted and counted, including the distinct-mitigations-lost number |
| correction is two writes | integration | retiring from one set and adding to another leaves the entity live in the second and absent from the first — never in neither |
| two sets, one pair | integration | same charge → **two labelled operators**; retiring one set's member leaves the peer's coupling live |
| co-opetition | integration | one entity in a `NAND` set and a `none` set, both readable **and the notice fires on an `add` too** (`set reused · added 1 · now 2 live` then `Acme is also in competesWith · 2 sets over it`), **and on a `merge` too** (the standard `merging into <entity>` line, then `Acme is also in competesWith · 2 sets over it`), **and** the overlap notice is appended after the standard line (`set created · 1 member · none · partner` then `Acme is also in competesWith · 2 sets over it`) |
| decision | integration | `options` (`NAND`) and `chosen` (`none`); no pair carries two mechanisms |
| pool decision | integration | several `chosen` members with **no** `NAND` `options` set is **accepted** (not refused), and the `decision` read reports every `chosen` member with a count |
| `IMPL` set | unit | an `IMPL` set of n members has exactly **n** couplings and **no** `member↔member` operator |
| belief cost | unit | a `NAND` set of n members has exactly **n + C(n,2)** couplings; a `none` set has **0** operators |
| no label warnings | unit | a set write emits **no** `undeclared_relation` warning, however many pair operators it creates — the label is a declared word |
| expansion on promotion | integration | a `draft` member has no pairs; on promotion its pairs appear with no second set write, **and** a pair another set prices with a *different* mechanism **or that carries a bare edge of a different type**, or whose **priced pairs** include a differing-mechanism operator whatever wrote it, or that the **derived-over-asserted guard** would refuse, is **skipped and reported in the receipt**, not written, **and the couplings it did add are counted in the same receipt** |
| **rebuild parity** | integration | after `rebuild_all`, a set's membership, liveness and charge are identical to before — including a set the journal saw retire then re-add — **and the journal's operator ids match the recreated operators**: with two same-charge sets on one pair, retiring one set's member deletes exactly that set's operators (counted, e.g. `5 couplings removed · now 4 live`) and leaves the peer's coupling live |
| **expansion DIFF** | integration | after a promotion, cascade or direct deprecate that keeps a pair, that pair still carries the **same operator id** and its mitigations; only pairs the fold no longer produces are deleted and counted |
| resurrection | integration | retire a member, then add it again → live again, its couplings re-derived and counted |
| **cascade arm** | integration | deprecating or superseding a whole deletes that set's pair operators and counts them, and the #15389 preview's count matches the deletions actually made |
| **direct currency write** | integration | deprecating a **member** directly deletes only that set's pair operators and counts them; deprecating a **source** deletes the whole set's operators, counted, and its memberships still render |
| journal-less build | integration | with `TORTOISE_EVENT_LOG_BASE_DIR` unset on an embedded SDK, `set` returns §7.6's `journal unavailable` and writes **no** `hasMember` edge and no operator — no success receipt is emitted |
| **deleted member** | integration | a member live in two sets (a `NAND` and a `none`) writes `memberRetired` for **both** `setId`s, deletes both sets' incident pairs, and returns **one** receipt of the form `N couplings removed · M mitigations lost · deleting point:<id>` with the summed counts, leaving no operator input dangling; the reads count it as hidden rather than returning a live member with no node |
| **deleted source** | integration | `delete_point` on a set's source deletes that set's operators and counts them **and the distinct mitigations lost** (`15 couplings removed · 2 mitigations lost · deleting source:<id>`), `(source, word)` becomes free, and `browse` stops rendering the set; the delete **closes the fold of EVERY `setId` sourced at that entity — `memberRetired` for every live member of each** (a fold close, not a bucket) **and deletes every one's operators**, so a source holding two sets (a `NAND` and a `none`) leaves **neither** resolvable and a `set=<id>` read of the `competesWith` one returns the **bare** empty line (`0 competitors`, no hidden-member clause), while the peer's `partner` set is addressable by no read selector at all and **re-creating that id does not revive it** — the close is per-`setId`, with the IDENTITY arm (source still carries a `hasMember` edge) as a second, independent guard |
| **non-current source** | integration | **both directions**: a set sourced at a non-current entity carries **0** pairs and renders in `browse` with the source's terminal word appended, members counted not bucketed; **on that source's promotion its pairs are added and counted** in that currency write's receipt — `n` for `IMPL`, `n + C(n,2)` for `NAND` — with no second `set` write |
| set-addressed read word | unit | `competitors` / `participants` / `decision` each accept only their own word's set (a mismatched `set` is one of `unknown set or word`'s two causes), never a count under the wrong label |
| set-addressed arguments | unit | `participants(set=<id>)` and `retire(set=<id>)` are accepted with `source` omitted (`word` is never a read parameter); a stale `source` beside a `set` raises neither `source unresolved` nor `anchor absent`; `set` on `add`, `merge` and `browse` is a schema usage error emitting no refusal text (not one of the fifteen states); `participants(set=<id>)` and `retire(set=<id>)` are accepted with `source` omitted; a `retire` that retires nothing **on an EXISTING set** returns `retired 0` alone (`retired 0 · now 0 live` when it ends drained), while a `(source, word)` address with no `setCreated` record is `unknown set or word`; and `unknown set or word` means the `set` id names no set of the kind asked for — no `setCreated` record, or the record's word is not the selector's — never for a recorded id of the right kind that merely has no live member |
| source-omitted write | integration | an `add` / `merge`, or a `competitors` read, with `source` omitted resolves the seeded organisation anchor; **`participants` with neither `set` nor `source` is a schema usage error, never a guaranteed-empty anchor read**, and **`decision` with neither `set` nor `decision` is likewise a schema usage error emitting no refusal text — never a silent `options: 0 (nand) · chosen: none`**, and **with `set` present the read resolves the decision event from that set's `setCreated.source` and reads `chosen` at that source, so the receipt always carries BOTH halves** (a supplied `decision` is ignored, `set` being the only addressing input)**; on an anchor-less graph it returns `anchor absent` and writes nothing. **A `set`-addressed call is exempt**: `set` is its only addressing input, so an anchor-less graph does not refuse it, and **a stale `source` beside a `set` raises neither `source unresolved` nor `anchor absent`** (`unknown set or word` is the only id failure) |
| **terminal doors** | integration | `invalidate` / `retract` / `archive` / `supersede` re-derive exactly as `deprecate` does — a retracted member's pairs are deleted and counted, and no operator retains a member every read hides |
| refused write is inert | integration | an `add` or `merge` refused by the pre-flight leaves this set's operators, mitigations and journal untouched, and emits the performable third part |
| merge (composite write) | integration | one receipt carrying every event; the **couplings** counts are actual pair operations (a net-delta implementation fails) and the member counts are distinct |
| set markers | unit | a minting `add` emits `set created` and an `add` resolving to an **existing** set emits `set reused` — never both, never neither; a `merge` emits **no** marker **except one that MINTS** (no `setCreated` record at entry, **or no live members at entry** — a re-run's drain, or a set already drained), which emits `set created` and no operation label; a `retire` emits no marker; and where a marker IS emitted it is the **first field**, whatever operation label trails it |
| write receipts | unit | every §6.3 shape emits its clauses in the pinned order; a zero count omits count and noun TOGETHER; `now N live` appears only when the live count changed; every currency write (skip-only included) and every merge carries its label LAST (`promoting`/`deprecating`/`invalidating`/`retracting`/`archiving`/`superseding`/`deleting`/`merging into …` — the label is the transition's present participle plus `<entity>`) — except a merge that MINTS (no `setCreated` record at entry, **or no live members at entry**), which emits the create form with no label; a `set`-verb `add`/`retire` receipt and `sets unchanged` carry none |
| interrupted merge, re-run | integration | re-running completes it, emits the listed form with zero counts omitted, and does not double-report; **a merge whose retire half drained the set and then died re-runs as a CREATE** (`set created · 1 member · …`) under a new `setId`, never as `merging into …` |
| entity rename | integration | emits `sets unchanged` and touches no set |
| read filtering | integration | each bucket counted and named: five ending words, the legacy flag, `isClosed`, terminal slot, journal `memberRetired`; the `N ended (<word> <count>, …)` clause carries **all eight rendered forms, the stage id included** (so no hidden member is silent); a `draft` shown and labelled |
| read-line templates | unit | an option line renders `<member> · in <word> (<setId>)`; a `participants` line renders `<member> · in participants (<source>)`; a `competitors` line renders `<member> · shares N set(s) with us: <word> (<source>)` and **never** uses the `in <word>` template — so the two `in <word> (…)` forms are NOT unified |
| reads | integration | **a `competitors` / `participants` / `decision` read against a source with no set returns `0 competitors` / `0 candidates · not competitors` / `options: 0 (nand) · chosen: none` (the candidate form keeps its discriminator, so a test cannot be written against a bare `0 candidates`) — never `unknown set or word`, whose only causes are a `set` id naming no set of the kind asked for (no record, or a word ≠ the selector's) — a caller-supplied `word` cannot reach it, the list being closed**; browse returns one line per set **carrying its `setId`** plus a summary line (`3 sets · 14 members across them`); the `read` selector **defaults to `browse`** when omitted (pinned by `test_the_choices_read_defaults_to_browse`; browse is the only selector that takes no argument at all — `competitors` reads with `source` omitted only by resolving the anchor — so omission is not a silent choice between reads); competitors / participants / decision each selected by its argument; **each competitor line carries its shared-set count and the zero form `shares 0 sets with us`**; candidates never called competitors; **browse returns one line per set and, on an empty graph, emits `no sets recorded · start one with set(operation="add", source=<your product>, members=[…], word="competesWith")` — silence is a failure, and the receipt names a complete legal call** |
| source rules | unit | a **charged word at a market** → `market source charged`; feature-vs-feature on a product → `word not permitted for this source` (refused **before any write**); endpoints whose kinds the word does not permit → `kind pair not permitted` (refused **before any write**). Each a named state, not a generic failure |
| onboarding seed | integration | both anchors link or neither does (a failed second prompt leaves no partial link), and the seeded **organisation** is what a **source-omitted** `competitors` read (and write) resolves as the source; an anchor-less graph fires `anchor absent` |
| feature set at a decision event | integration | two features sourced at a decision event are **accepted** and priced (`NAND`, `n + C(n,2)`) — the call `word not permitted for this source` tells the caller to make |
| concurrency | integration | two simultaneous appends **in one process** → one set (the resolve-or-mint lock) |
| merge on a set it drains | integration | a merge that retires **every** live member and adds `members` in the SAME call completes on the set's **entry `setId`** — one browse line before and after, `(source, word)` stays unambiguous, the receipt is the NON-create form ending `merging into <entity>`, and **no `setCreated` row is written**. Contrasts with `drained then extended` (a later call mints) and `interrupted merge, re-run` (an entry-observed drain mints) |
| partial close (stale id) | integration | a set whose fold rows are live but whose source carries **no** `hasMember` edge is not resolvable, is not rendered by `browse`, and does **not** make `(source, word)` ambiguous → the next `add` emits `set created` (**no** browse line before — the stale set is not rendered — and **two** after, both ids addressable by `set`, the minting write being what puts the edge that revives the stale id); the NEXT `add` / `merge` on that `(source, word)` returns `ambiguous set` naming both ids; `retire(set=<staleId>, retire=[<the ids the ambiguity refusal printed>])` clears it |
| drained then extended | integration | drain a set, then add a member → a **new** `setId`, `set created`, one browse line, and `(source, word)` unambiguous; reading the **drained** id returns the empty receipt, not a refusal (a `set` id **with** a `setCreated` record but no live member is empty; an id with no record at all is `unknown set or word`) |
| concurrency residual | integration | a cross-process duplicate is detectable as two live sets sharing `(source, word)`; mint-or-find **refuses** naming both ids; the repair is `retire` addressed by `set` with the member ids the ambiguity refusal printed (the only listing a word with no read selector has), after which the drained set is not a set and the ambiguity clears |
| refusals | unit | fifteen states, each with its own third part — including the **same-name anchor collision** (ids shown), **pair already priced**, **bare edge**, and **ambiguous set**; the combined case collects unresolved names, runs **every** pre-flight refusal over the resolved set, and if one fires **nothing** is written and only that refusal is reported |
| zero resolved members | unit | a write whose members ALL fail resolution writes **nothing** (no `setCreated` row, no edge, no operator) and returns the `member unresolved` lines **unless a grammar state or pre-flight refusal fires, in which case the refusal alone is reported**; an empty `members: []` is a schema usage error; and neither leaves a drained set in the journal |
| partial write | integration | one unresolved name in a three-member call → the two resolved members land (edges + live members) **and are expanded — their couplings created and counted**; the reply carries both the `set created` and the `member unresolved` text; no operator references the unresolved name |
| routing | end-to-end | "who are our competitors", "our rivals", "competitive landscape" each reach the read without being told the section name |
| dummy proof | end-to-end | a fresh model, given only the surfaces, writes **one** set for three rivals; a second adding a fourth lands on the same set; a third with no anchor gets the three-part refusal |
| **mechanism removed** | unit | `declared_mechanisms(label='competesWith')` returns **no** `NAND` binding, and a `relation: "competesWith"` write no longer produces a two-way exclusion |
| words stay declared | unit | `competesWith` and `options` are in `declared_relation_predicates()`; **`declared_mechanisms(label='options') == []` as well as `declared_mechanisms(label='competesWith') == []`** (either row keeping `fromKind` fails here, which is the §8 trap); and a **`NAND` `options` set write** as well as a `competesWith` one carries neither `undeclared_relation` nor `mechanism_mismatch` in `warnings` |
| tolerated note | unit | a **product→feature** `hasPart` set is accepted directly (#17016 declared `hasPart` for `product-strategy:product -> product-strategy:feature`) and writes `label="hasPart"` — no `UNDECLARED_PAIR` note |
| docs | grep | no row presents **two entities** as a NAND pair without the set shape, **and** every locus carries Appendix A's text — the MIT author repo, its dashboard mirror, the plugin bundle (re-synced line-for-line, fence-tag sites re-pinned), agent-infra's fleet copy, **and** the copy an installer writes onto a box (harness roots differ by installer, so grep the right one: fleet `.claude`/`.codex`/`.cursor`/`~/.pi/agent/skills`; product `.claude`/`.agents`/`.cursor`/`~/.pi/agent/skills`/`~/.hermes/skills`), which has TWO producers: the fleet installer (`agent-infra/scripts/install-tortoise-skills.sh`, cloning agent-infra `main`, so that path mirrors the FLEET copy) and the product installer (`website/apps/dashboard/public/install-tortoise-skills.sh` — served as `app.premiselabs.co/install-tortoise-skills.sh` and named in the onboarding doc, which curls that script; the script itself curls `$SKILLS_BASE/<name>/SKILL.md` — the SERVED MIRROR). This is the **target state, and it is reached in order**: `tortoise-skills-and-integrations#16` merges the author copy first, the `--sync` that follows re-derives the mirror and the pin, the plugin bundle is then re-synced from that mirror, and agent-infra's fleet copy is edited in its own worktree (agent-infra#4379). **All five paths fail this row while #16 is open; after #16 merges, four still fail until their own step lands** — the mirror and the plugin bundle until the `--sync` and the re-sync, the fleet copy until #4379, and the installed copy until its producer's step: on a fleet-installed box it is the fleet fork, so it clears only after #4379 has merged AND the box's `~/.pi/agent/skills` has been refreshed (the fleet installer, or the agent-infra sync `sync.sh` → `pi-bootstrap/setup.sh` — or `cell-install.sh` on a cell; both copy the checkout's `skills/` tree into the pi root and touch no other harness root, and `setup.sh` keeps a symlink farm that already points into the checkout, where a `git pull` is the update, while `cell-install.sh` has no such arm and fails its `cp` on one), while on a box installed by the PRODUCT installer it is the mirror, so it clears with the `--sync`, the dashboard deploy **and a re-run of that installer on the box** (a real copy is a snapshot: nothing refreshes it afterwards — a symlink farm is the exception, since the checkout is what is read) — and it does **not** need #4379. Which copy a box holds is answerable on the box: the product installer writes a `$DEST/.tortoise-skills-version` sidecar with `source=<its base url>` and a `sha256.<skill>=` line per skill, and the fleet installer writes no stamp — but presence alone only proves a product install ran there at some point (a later fleet install or sync leaves the sidecar in place), so identity is the **digest**: `sha256sum` the installed `SKILL.md` and compare it to the recorded line. None of the five loci may be hand-edited from this repo (the pin gate reds on the mirror, `--sync` reverts the edit, and the installed copy is overwritten by every re-run), so a grep run today reds on all five as a schedule, not as a defect — and the installed path is the one to grep for the box's own answer. — ⛔ claim-pair rows (`finding opposes option`, `issue blocks issue`) are **out of scope and must stay**: §7.2/§7.3 keep the pair form for claims |

---

## Appendix A — the replacement text for every skill locus (four shipped, one installed)

Same text in every locus, so they cannot diverge again.

**Removed — BOTH rows, because the loci teach different things.** Neither survives; all four shipped loci get the same inserted text, and the installed copy inherits whichever copy its installer read (the fleet fork or the served mirror).

In the **author** repo (`daniel-ospina/tortoise-skills-and-integrations`), **byte-for-byte** in the dashboard mirror derived from it, and **line-for-line** in the plugin bundle re-synced from that mirror — every line identical except the five fence opens the bundle tags ```` ```text ```` where the mirror leaves a bare ```` ``` ````, at exactly the sites pinned for this skill in `SKILL_FENCE_TAG_SITES` (`tests/test_claude_plugin_bundle.py` asserts every other line is identical, and permits this difference to disappear — a bundle re-synced after the tag is fixed upstream is byte-identical, the only permitted direction). "Byte-for-byte" is therefore right for the mirror and false for the bundle: a `sha256sum` of the two will not match, so compare them with `diff`:

> `| **mutuallyExclusive** | NAND | bidirectional (A↔B) | "A and B can't both be true" — "Feature competesWith Competitor" |`

In the **fleet** install of `skills/how-to-use-tortoise/SKILL.md` (agent-infra's hand-maintained copy, which is the **unidirectional** form — the divergence §2 D3 measured; the author repo's copy is the bidirectional form above):

> `| **opposes** | NAND | unidirectional (A→B) | "Feature competesWith Competitor", "Issue blocks Issue" |`

Any other row presenting **two entities** as a NAND pair (`competesWith`, `opposes`, `mutuallyExclusive`) is removed too —
the grep in §9 is the check, and it must run against all five paths. ⛔ **Claim-pair rows stay**: `finding opposes option` and
`issue blocks issue` are claims, not market facts, and §7.2/§7.3 keep that form.

**Inserted** (a valid table — header, delimiter, one row per line). ⚠️ **This is the text `tortoise-skills-and-integrations#16` carries** — the AUTHOR copy. It is *not* yet in the served mirror: that mirror is derived (see the mirror note below), so it changes only when `--sync` runs after #16 merges, and the plugin bundle changes only when it is re-synced from that mirror. Until then both of those loci still carry the retired row, and this Appendix is the proposal, not a description of the tree.

> `### Choice sets — when several things stand in the SAME relationship`
>
> `**A single thing** gets a predicate (\`hasPart\`, \`addresses\`). **Several things standing in the same relationship** get a SET — one source entity plus its members — and the word you pass derives the set's charge:`
>
> `| a choice set | charge | what it says |`
> `|---|---|---|`
> `| competitors | \`NAND\` | These are alternatives for the same choice. Record the set, not a pair. |`
> `| collaborators | \`none\` | These are used together. A partner set carries no charge — collaboration is not evidence, and a charged partner set would collide with a competitor set over the same pair. |`
> `| \`mutuallyExclusive\` between two entities | — not a set | A pair is a claim, not a market fact, and takes no charge. To say two companies compete, put them in a set — that set IS charged \`NAND\`. |`
> `| \`mutuallyExclusive\` — claims only | \`NAND\` | "A and B can't both hold": "Issue blocks Issue" and "finding opposes option" stay CLAIM pairs and keep the pair form. Never two entities. The retired spelling \`opposes\` resolves here and warns. |`
>
> `**Three words, one per belief:** \`mutuallyExclusive\` (\`NAND\`) · \`hasPart\` (\`IMPL\`) · \`hasMember\` (\`none\`).`
>
> `- **Write with \`tortoise_choices\`** — \`operation: "add" | "retire" | "merge"\`. On the SDK the same write is the underscore-private \`_choice_set_write\` (not a public door yet), so use the MCP tool rather than a private method. ⛔ A bare \`hasMember\` EDGE is refused: a membership needs its set record, so the fold that computes membership would never see a bare edge.`
> `- **Read with \`tortoise_graph_overview(section="choices", read=…)\`** — \`browse\` (the default: every set, with the id you pass as \`set\`), \`competitors\`, \`participants\` (candidates in an arena — NOT competitors), \`decision\` (a decision's options and what it settled).`
> `- **Older spellings are synonyms, not errors** — \`competesWith\` / \`options\` → \`mutuallyExclusive\`, \`participants\` / \`partner\` → \`hasMember\`. The reply echoes both (\`word_echo: {asked, stored}\`) so you can confirm what was actually stored.`
> `- **\`chosen\` is not a word, it is a redirect** — recording a choice is an \`selectedIn\` edge from the option to the decision.`
> `- **Belief cost is per set, and grows quadratically** — a \`NAND\` set of n live members has \`n + C(n,2)\` couplings; \`IMPL\` has \`n\`; \`hasMember\` has \`0\`. A \`draft\` member counts in \`N members\` but prices no pairs until promoted.`

**What changed between this Appendix's draft and the artifact — and why.** Two review rounds read the
artifact against the engine and against the tree; every item below is one of their findings, recorded so a
later reader does not "restore" a defect. ⚠️ **The draft quoted above was not itself wrong about most of
this**: it specified a four-row table and nothing else. The defects were made in the ARTIFACT — the door text
and bullets this Appendix did not specify, which the first implementation filled in.

1. **The pair row's charge cell was wrong twice over.** The signed-off draft said `no`; the first repair said
   `none`. Neither is right, and `none` is the worse of the two because it **names a real charge belonging to a
   different word**: `WORD_CHARGES` is `{mutuallyExclusive: NAND, hasPart: IMPL, hasMember: none}`, so `none`
   is `hasMember`'s charge. The row is about the **pair** form, which is not a set and takes no charge at all;
   `PERMITTED[ENTITY]` permits `mutuallyExclusive` at charge `NAND`, so the company-vs-company SET is the thing
   that is priced. The cell now reads **"— not a set"** and the sentence names the charged set instead.
2. **The first artifact's intro duplicated the `competitors` row** two lines above a table that already
   carried it. The intro now states the rule (one thing → predicate, several things → set) and lets the
   table carry the rows. This was the artifact's defect, not the draft's — the draft had no intro.
3. **The first artifact pointed at the SDK for the write** (`sdk._choice_set_write`, `_choice_set_read`).
   Both are underscore-private, so a skill telling a customer to call them advertises a method that is not a
   public door. The text now points at the MCP tool and says why. Again the artifact's, not the draft's.
4. **Nothing, anywhere, said what `read` does when omitted.** The surface defaults to `browse` (pinned by
   `test_the_choices_read_defaults_to_browse`); "the selector is enumerated" said nothing about omission,
   which is the case a caller actually hits. §7.1, §7.4 and §9 now all say it.
5. **The draft treated the two copies it named as if both were authored, and the two loci it never named as
   nothing to do** — see the next note. Its instruction was wrong for the mirror (an in-place edit reds a per-PR
   gate and the derivation reverts it) and right for the fleet copy, which is hand-maintained and does take the
   text directly; and it named neither the author repo, where the text is actually written, nor the plugin
   bundle, which is re-synced from the mirror and would have kept shipping the retired row. This one IS the
   draft's, and it is the expensive one.
6. **The locus table counted four, and named one producer where there are two.** The copy an agent actually reads
   (`~/.pi/agent/skills/how-to-use-tortoise/SKILL.md`, and the other harnesses' roots) was the missing fifth path, so
   §9 could read green while the box still taught the retired row; and that copy is written by EITHER installer —
   `agent-infra/scripts/install-tortoise-skills.sh` (the fleet fork) or the product installer
   `website/apps/dashboard/public/install-tortoise-skills.sh`, which the onboarding doc tells users to run and which
   curls the SERVED MIRROR — so whether it needs agent-infra#4379 or the `--sync` depends on which one wrote it.
   Item 4 above also had to be corrected in the other direction: §7.4 **does** state the omitted-`read` default.

⚠️ **This skill reaches an agent from FIVE paths: four it ships from, and the copy an installer writes onto a box. Only one of the five is authored at all — the MIT repo's copy — and the others follow it or fork it: the mirror and the plugin bundle descend from it, while agent-infra's copy is a hand-maintained fork that predates it (its file's first commit is older than the MIT repo's creation) and disagrees with it — the divergence §2 D3 measured, and why that copy needs its own edit (#4379) instead of a merge here. The installed copy descends from whichever installer wrote it: the fleet fork, or the mirror.**

| locus | who owns it | how it changes |
|---|---|---|
| `daniel-ospina/tortoise-skills-and-integrations` → `skills/how-to-use-tortoise/SKILL.md` | **the author** (MIT repo) | edit there, merge |
| `website/apps/dashboard/public/skills/how-to-use-tortoise/SKILL.md` (served at `app.premiselabs.co/skills/…`) | a **byte-derived mirror**, pinned in `config/served-skills-upstream.yml` (#4643) | `uv run python tools/served_skills_parity.py --sync` **after** the author merges — it re-derives the mirror, the pin and the `website/skills/*.skill` archives in one commit. ⛔ Never hand-edit: `tests/test_served_skills_parity.py` reds on the pin mismatch and `--sync` reverts the edit |
| `skills/how-to-use-tortoise/SKILL.md` in **agent-infra** | hand-maintained there | edit in an agent-infra worktree (a hub write is frozen by the target-repo guard) |
| `plugins/tortoise/skills/how-to-use-tortoise/SKILL.md` (the Claude-plugin bundle, published via `.claude-plugin/marketplace.json`) | hand **re-synced** from the served document | re-copy from the mirror and re-pin `SKILL_FENCE_TAG_SITES` in `tests/test_claude_plugin_bundle.py` — that test requires the bundled copy to be the served document line-for-line, with differences ONLY at the pinned fence-tag sites. That test asserts against the constant `SKILL_FENCE_TAG_SITES` and its failure message prints `found (…)`, so take the new sites from that line — the constant is re-pinned by hand, never derived. A mirror that changes the line count moves every pinned site below the insertion point, and the `len(shipped) == len(served)` assertion fails until it is re-synced |
| `~/.pi/agent/skills/how-to-use-tortoise/SKILL.md` — the copy on a box (harness roots differ by installer: fleet `.claude`, `.codex`, `.cursor`, `~/.pi/agent/skills`; product `.claude`, `.agents`, `.cursor`, `~/.pi/agent/skills`, `~/.hermes/skills`) | **derived at install time** from the agent-infra row above (fleet installer, `agent-infra/scripts/install-tortoise-skills.sh`, cloning agent-infra `main`) **or from the served mirror** (the product installer `website/apps/dashboard/public/install-tortoise-skills.sh`, which curls `app.premiselabs.co/skills/<name>/SKILL.md`) | re-run the installer that wrote it. On a fleet box, `~/.pi/agent/skills` alone is also refreshed by the agent-infra sync (`sync.sh` → `pi-bootstrap/setup.sh`) or by `cell-install.sh` on a cell; the project-scoped roots (`.claude`, `.codex`, `.cursor`) are written by the installer only, so they refresh only when it is re-run. ⛔ Merging a PR changes nothing for a running box: a real copy is a snapshot, so a stale copy keeps teaching the old rows while every gate is green (a symlink farm is the exception — the checkout is what is read). Which copy a box holds is answerable on the box — the product installer writes `$DEST/.tortoise-skills-version` with a `sha256.<skill>=` line per skill, the fleet installer writes no stamp — but presence alone only proves a product install ran there at some point, so identity is the **digest**, not the file's existence |

⛔ **No tool writes `plugins/`.** `--sync` covers the mirror, the pin and the archives only, so the plugin
re-sync is a manual step in the follow-up PR or the bundle ships the retired row to plugin customers while
every other gate is green.

## Appendix B — the served description (surface 1), verbatim

Both verbs' text lives here so surface 1 is placeable rather than described.

**`set`** — record a set of things that are alternatives, collaborators, or members of an arena.

- `operation: "add"` — *"Add these things to the set sourced at `source`, named by `word`. Re-adding a member already
  present changes nothing. The set's charge follows from the word."*
- `operation: "retire"` — *"End these memberships. Their couplings are removed and their mitigation history is lost, and
  the reply counts both. Pass `set` to address one set — browse prints each set's id — which is required when two sets share a
  source and word."*
- `operation: "merge"` — *"Retire `retire` and add `members` in one call: use it when two things became one."*

**reads (`graph_overview(section="choices")`)** — the `read` selector:

- `browse` — *"List the sets recorded, one line each: source, word, charge, member count, and the set id you pass as
  `set`."*
- `competitors` — *"Our competitors: the live members of our NAND set other than us, with the sets each shares with us.
  Also answers 'our rivals' and 'competitive landscape'. Optional `set` names one set instead of resolving by source."*
- `participants` — *"Who else is in an arena. These are CANDIDATES, not competitors. Optional `set` names one set."*
- `decision` — *"A decision's options and what it settled. Optional `set` names one options set."*
