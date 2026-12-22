---
title: "The decision process and its options — decision as a lifecycle-bearing event, options as entities, and a read-only scenario for ranking"
type: engineering
domain: data
doc_status: live
created: 2026-12-03
updated: 2026-12-04
ownedBy: epistemic-team
subjects.team: epistemic-team
aboutObjects: tortoise-ontology
aboutSubjects: tortoise-state-model
governingAgreement: "#15147"
---

# The decision process and its options

**Plan of record** for **#15147**. It states the design; the issue is the tracker and
carries the subtasks that build it.

**⚠️ Authority note.** This note **reverses** an owner-approved position
(`docs/plans/2026-11-15-state-lifecycle-and-pipelines.md` §2/§3/§8 — #11824
with #11825 / #12108) and **#13100 (S7)**, which shipped it. **§1.1 is the authority for
that reversal**, and the two `OVERRIDES` lines it carries are recorded on **#15147**
(S1) and pointed at from #13100 — that issue is closed and cannot hold them.

**Why it exists.** The Decide skill (`skills/tortoise-decide/SKILL.md`, `graph-scripts/decide.py`) writes
options, criteria and evidence as **Point kinds**. #14910 says they must not be kinds. Both are right, and the
gap between them is that **priority has no design** — lifecycle model §9: *"How much a goal matters, and whether
it carries a pass/fail at all … it needs its own design."* This note settles the decision/option half.
Priority is out of scope (§9).

**⚠️ Notation superseded — the selection is an edge, not an `outcome` slot.** This note was written against an
`outcome` field on the decision event. That field is **retired from the model and the read contract**: a decision's
selection is one `(option)-[:selectedIn]->(:Event)` edge per chosen option, paired with the menu's
`(option)-[:consideredIn]->(:Event)` edges, and the role is **derived** from those edges **plus `endedAt`**,
never stored. (The decision is an `:Event` carrying `eventKind: decision`, not a `:decision` node —
`ONTOLOGY.md` §5 declares `decision` an `eventKind` on `:Event`, and §3.9 spells the edge
`(any entity)-[:selectedIn]->(:Event)`.)

**The shipped state rule, which replaces §1's three-field reading.** A decision is **concluded** when `endedAt` is
set and its status is `live`, or when it is `superseded` after concluding (superseding a concluded decision keeps
the selection it made — `live.py` refuses only a `deprecated` record that carries a selection). Its selection is
its `selectedIn` edges, **zero or more**; zero edges is a real concluded state — *concluded without choosing*, the
successor of this note's recorded `none` — and it still owes §6's close reading. `deprecated` is called off and
never carries a selection; a `superseded` record carries none when it was replaced before concluding — and a
`superseded` record with zero edges cannot be told from *replaced before concluding* vs *concluded without
choosing, then replaced* (the fields are identical; recorded, not hidden). §1's table
is **superseded as authority and kept as the record**: the row names and the `endedAt`/`word` columns still read, and §5's
`concluded` row is the authority (`live`, or `superseded` once replaced — concluded-then-replaced only; a
`superseded` record with zero edges is the undecidable shape noted above); the `outcome` column is replaced.

⚠️ **The table rows govern; the prose beside them is stale.** `docs/ONTOLOGY.md` §4.5's sentence after its table
still says *concluded when it is finished and `live`*, and that *`deprecated` and `superseded` records never carry
a selection edge*; §5 repeats the same narrow sentence under its own copy of the table. The first contradicts the
`concluded` row (status `live`, **or** `superseded` once replaced, zero or more `selectedIn` edges). The second is
right about `deprecated` — that is precisely what `live.py` refuses — and wrong only about `superseded`, which
keeps a selection it made before being replaced. The rows and the door rule are what shipped; this note records
the inconsistency instead of repeating the prose.

**⚠️ One word, two populations — a defect in the model's vocabulary, recorded on #15147.** The **broad** sense is
the state table's `concluded` row above, and it is edge-aware: a `superseded` record is concluded when it kept its
selection. The write door `lifecycle_vocabulary.read_decision_state` is **edge-blind** — it judges
`(status, endedAt)` only, so its refusal text calls only `endedAt` + `live` "concluded" and files `superseded`
under "ended"; it neither implements nor refutes the broad row. `lifecycle_vocabulary.is_decision_concluded` and
`decision_lifecycle.concluded_decisions` use the same word for the **narrow** question — finished *and carrying at
least one* `selectedIn` edge, §8.5's "we decided *something*" read. A lane re-implementing §1 must use the table
row's broad sense; a lane calling either predicate gets the narrow population.

**The role derivation carries the gate it depends on.** `decide_wiring.participation_roles` reads the two edge sets
**and `endedAt`**: selection edge present ⇒ `selected` (either end state); absent and not ended ⇒ `considered`;
absent and ended ⇒ `rejected`. A selection with no `consideredIn` edge is an incomplete record reported as
`selected_not_in_menu`, not a fourth role. Without the `endedAt` gate every option of an **open** decision would
read `rejected`.

The authority is `docs/ONTOLOGY.md` §3.9 (the predicate pair and the derivation), §4.5's **decision state table**
and §5's copy of it (the rows and the field→edge replacement — not the stale prose beside them, noted above); the
implementation is `tortoise/lifecycle_vocabulary.read_decision_state`, `tortoise/decide_wiring.py` and
`tortoise/decision_readings.py`.

**What this banner settles besides the notation.** The note's reasoning stands, but three blocks it left open or
stale are settled here: §3's ⛔ carrier blocker and §10.3's ⛔ carrier sub-item are **RESOLVED** — the shipped
answer is that the role needs **no carrier at all**, so no owner ruling is outstanding; §1.1's cost items 1–4 are
**landed** (the Event `status` field is on the props lane, `consistency._STATUS_COMPARED_LABELS` includes
`Event`, and `Event` is in `search_engine._STATUS_FILTERED_LABELS`); and §6's *"an Event `status` is
unwritable"* is **superseded** — the write exists. Everything else — the read-only scenario, the close-time
readings, the per-decision rejection rule — stands as written.

---

## The design in one paragraph

A decision is an **event with a lifecycle** spanning a deliberation — it opens, is worked, and closes. Its
options are **ordinary entities**, not a kind: a candidate that does not exist yet is `draft`, one that already
exists is whatever it already is. The participation is an **edge** that says, per decision, what happened to
it. Ranked confidence comes from a **scenario** — a read-only calculation over the committed graph plus that
decision's drafts, which writes nothing and can be re-run at any point while the decision is open. When the
decision closes, the numbers it saw are written as **readings** — the audit record. Nothing here needs a new
kind, a new status word, or a fork of the graph.

---

## 1. The decision is the process

`eventKind: decision` covers the whole deliberation, not the instant of choosing ("deciding" is in progress;
"decided" is past). **The record exists before the deliberation happens** — that is the point of §1.1.

**The legal states, and what each owes.** ⛔ **This table is the authority for the design as argued** — the prose
below explains it, it does not extend or qualify it. (The banner above replaces its `outcome` column with the
shipped `selectedIn` edges; `ONTOLOGY.md` §5 is the shipped copy.) Any other combination of the three fields is
**refused at the write door**, not classified.

| name | `endedAt` | outcome | word | owes |
|---|---|---|---|---|
| planned, not opened | absent | absent | `draft` | nothing |
| open | absent | absent | `live` | nothing yet |
| concluded | set | the selected option's id, or the literal `none` | `live`, or `superseded` if a later decision replaced it | the option set (§3) and a close reading (§6) |
| called off | set — the deliberation's end, or the call-off time if it never opened | absent | `deprecated` | nothing |
| replaced before it concluded | set — the supersession time, or the call-off time if it never opened | absent | `superseded` | nothing |

⛔ **Superseded reading — kept as the record of the design, not as the current rule.** Everything from here through
*"key on the right thing"* reasons in the retired `outcome` slot. The banner's state rule above governs: concluded
is `endedAt` set with the word `live` (its `selectedIn` edges, zero or more), or `superseded` only where it had
already concluded — and the `outcome` column is replaced. The reasoning is kept because it is why the shipped design has a
concluded/not-concluded distinction at all.

**The `outcome` slot** is what makes "concluded" decidable, and it has exactly three values: **absent** (not
concluded), **an option id**, or **the literal `none`**. `none` is a value, not an absence — a decision that
concluded without choosing anything records `none`. Two consequences, both read off the table:

- a **`deprecated`** record never carries an outcome (a call-off that also recorded a winner is refused);
- a **`live`** record with `endedAt` set **must** carry one, while a **`superseded`** record may carry one
  (concluded, then replaced) or not (replaced before it concluded).

So the reads are, in terms of those two fields and never in terms of the word:

- **not finished** = `endedAt` absent (row 1 is *planned and not yet open*; row 2 is *open*);
- **finished** = `endedAt` set;
- **concluded** = `endedAt` set **and** an outcome is recorded — that is what "we decided something" means;
- **ended without an outcome** = `endedAt` set and no outcome — whether called off (`deprecated`) or replaced
  before concluding (`superseded`).

The word is never the finished-test, and `endedAt` alone is not the concluded-test. "Was a menu weighed?" is
answered by the **outcome slot** — and that is what makes the requirements in §3, §6 and §8.6 key on the right
thing.

### 1.1 This reverses a recorded, shipped decision

`docs/plans/2026-11-15-state-lifecycle-and-pipelines.md` §2, §3 and §8 carry an owner-approved position
(2026-11-16, #11824 with #11825 / #12108) that an event has **no** lifecycle, and **#13100 (S7)** closed on
2026-11-17 having shipped it:

- `tortoise/live.py:847` — `_EVENT_LIFECYCLE_STATE_REFUSAL`, raised at every door that imports it
  (`live.py:1192`, `:1211`), refusing **any** `status` on an `:Event`;
- `tortoise/planned_occurrence.py` (70 KB), whose header records that the planned-occurrence model exists to
  retire the very shape this note restores: *"Before this module there WAS a third case, twice over … Both
  halves are retired."*

**OVERRIDES:** the lifecycle model's "an event has no lifecycle" (§2, §3, §8; #11824 2026-11-16; #13100 / S7,
2026-11-17) **and `ONTOLOGY.md` §4.5** ("An Event is a dated fact — it carries no projection-owned state … the
projection declares **no Event `status` field and no Event state fold** … the consistency gate compares `status`
only for the Object/Subject families") — because a deliberation is **one record whose pre-open, open,
concluded and called-off states must read through the same id**, and the shipped plan + event pair splits it at
exactly the state that matters: #13100 routes a planned occurrence to a `core:plan` with `scheduled → held /
missed / cancelled`, and *then creates a second object* — "when it happens, the event is created and linked to
the plan" (`planned_occurrence.py:6-9`) — so the conclusion, the selection and the reasons behind it land on a
different id from the deliberation that produced them. A decision is one thing to ask about ("what happened to
D?"), and the answer must not depend on whether it had concluded yet. The four words are enough — **no new word
is needed** — because the fields carry the distinctions a word cannot. Owner ruling 2026-12-03 — **record pending**
on the
decision-lifecycle issue (§13), which does not yet exist; #11824 is CLOSED and cannot hold it.

**OVERRIDES (second, and separate because it is a different decision):** #13100's own rule *"a dated fact is
corrected by a later fact, never by a status flip on an earlier one"* (`live.py:854-855`) — supersession **must**
write the lifecycle word on the earlier event, because a replaced decision has to be findable *as replaced*, and
readers key on the word to tell a replaced decision from one that still stands. The dated fact's content is
untouched: the payload and `startedAt` do not change. Only the word does — plus `endedAt`, which is *set* at
supersession time if the earlier decision had not yet ended.

**What survives from #13100, with that one write carved out:** a correction never rewrites a dated fact's
payload or its `startedAt`, and a decision is revised by writing a **new** decision event — never by editing what
the old one recorded.

⚠️ **Superseded on the editing rule (#15688, 2026-12-09).** The paragraph above is the record of what #15147
decided then; `docs/ONTOLOGY.md` §4.5 now states the opposite for editing: a correction to what happened **does**
edit the event's content and times, while `status` stays a lifecycle write (a replacement still writes
`superseded` plus `endedAt` if unset). The `OVERRIDES` line above survives for the status flip, not for content or
`startedAt` immutability.

⚠️ **Be plain about the shape of this:** the sentence just quoted names the status flip itself as the thing that
must not happen, so this note overrides its **letter**, not merely a corollary of it. Lifecycle model §8 calls an
event *"a record you never edit"*, and supersession is that one edit. It is declared here, and in the OVERRIDES
line above, so a lane that meets `live.py:854-855` finds the departure instead of trusting it.

**What this reversal changes, and it is not inherited from #13100:** a called-off occurrence is now an Event
carrying `deprecated` rather than a plan reaching a `cancelled` stage. Under this note that Event **is** the
record of a deliberation that ended without a conclusion — whether it never opened or was abandoned mid-way. It
is not a claim that the deliberation produced a result, and it is still returned by reads (§8.8).

**What lifting it cost, so nobody discovers it mid-lane** — four surfaces, not one, and all four have landed:

1. ~~the refusal must come off `live.py`'s doors (`:1192`, `:1211`);~~ — ✅ **landed (#15147):** no `status`
   **key** is refused outright on an `:Event` any more — the word is still held to the four, and a decision to the
   state table; `_EVENT_LIFECYCLE_STATE_REFUSAL` survives only as the `outdated` refusal;
2. ~~`planned_occurrence.py`'s third-case retirement must be reshaped (the plan path stays valid for things that
   have not started; it simply stops being the *only* home for a scheduled occurrence);~~ — ✅ **landed
   (#15147):** the module header records the reshape — a planned occurrence is a plan, a process carries its own
   lifecycle on its own `:Event`;
3. ~~**the projection must declare an Event `status` field and fold** (`ONTOLOGY.md` §4.5 declares neither today),
   and the consistency gate — which compares `status` for the Object/Subject families only — must admit `Event`;~~
   — ✅ **landed (#15147):** `ONTOLOGY.md` §4.5 declares the Event `status` field (carried on the props lane —
   there is **no** Event state fold), and `consistency._STATUS_COMPARED_LABELS` includes `Event`;
4. ~~**`_STATUS_FILTERED_LABELS` omits `Event`** (`search_engine.py:148`), so no retrieval leg filters by it.
   Until the legs learn `Event`, an ended decision is returned by search **unconditionally** — safe, but not the
   model in invariant 8, which lets the caller ask for ended records rather than promising them always.~~
   — ✅ **landed (#15147):** `_STATUS_FILTERED_LABELS` includes `Event`, so the legs filter by the word and an
   ended decision is hidden only when the caller asks for current records — invariant 8's model.

Because `planned_occurrence` also feeds `_promote_incident_operators`'s read of an Event `status` (#7853), that
read must be re-checked rather than assumed.

---

## 2. Options, criteria and evidence are roles, not kinds

- **No `option` / `criterion` / `evidence` kind.** They are jobs things do in a decision (#14910). They stay
  absent from every kind vocabulary.
- **An option is any entity.** A work item that does not exist yet is a **`draft`** entity — ten candidates are
  ten drafts, which is what makes the candidate pool filterable for free and what makes "considered and never
  committed" a state rather than a cleanup problem. An option that **already exists** is simply that entity, at
  whatever lifecycle it already has (`live` is normal: the same work item can serve two decisions).
- **Any label can be an option.** `:Point`, `:Subject`, `:Object` and `:Event` are all valid epistemic
  endpoints (#7813 / #7902), so an option carries EP with no wrapper.
- **Size picks the kind, not the role.** A small "do" is a `WorkItem` (core; `dev:issue` is its subclass); a
  large one is a `Project` (core; `dev:epic` is its subclass) — `ONTOLOGY.md:1213-1215`, `:1507`. `WorkItem`
  does **not** cover both.
- **Criteria attach to the OPTIONS, never to the decision** — as `graph-scripts/decide.py:263` already does
  (*"Regular edges (IMPL/NAND from criteria/findings → options)"*). The desirable things a decision weighs are
  goals / indicators / targets (now available: `indicator` landed as a core Object kind with #7860 / PR #15118)
  or an adopted `standard`; they are the things an option is judged *against*, and the judgement is a claim on
  the option. §4 states the rule and why it matters.
- **Evidence** is the `:Source` behind a claim, not a node kind.

---

## 3. The participation edge

The relation between an option and a decision is an **edge**, and it carries what happened **in that decision**:

| on the edge | meaning |
|---|---|
| `considered` | weighed in this decision, no verdict here |
| `selected` | the option this decision resolved to |
| `rejected` | weighed and passed over |

**`live` never implies "selected here".** An option may be `live` and unselected in this decision, and a
selected option may already have been `live` for another reason. The edge is the record; the lifecycle word is
not.

**Selection is a trigger, not a guard.** When a decision closes and the selected option is not `live`, set it
`live` and give it a pipeline position. Nothing holds it there: it can be deprecated or superseded later on its
own merits, and that is correct behaviour.

**The entity's word is the join over its participations:** `live` if any decision selected it or the work is
needed anyway; `draft` if it has only ever been considered. One node; N decisions; the edges explain the
difference. This is what lets the same candidate be decided in one decision and still open in another.

**⛔ Never deprecate on loss.** Closing a decision must not retire what it did not choose. The same thing can be
rejected for one purpose and in use for another. Rejection is only ever answerable **decision-scoped**
(`rejected in D3`); a global "rejected" flag on an entity must not exist.

**Predicate.** The participation needs a **declared** predicate (ONTOLOGY §8 declarations; #14910 forbids free
text). `participatesIn` exists in `_VALID_EDGE_PREDICATES` (`edges.py:720`) and in
`RECORD_CARRIED_STRUCTURAL_RELS` (`:1287`), but it means actor participation in an occurrence (ONTOLOGY §3.6,
`Subject → Event`); overloading it is a judgement call to make explicitly, not to assume. **§10.3 settles it:
purpose-built, never an overload.**

✅ **RESOLVED (#15147) — the carrier question below is answered: the role needs no carrier at all.**
`decide_wiring.participation_roles` derives it from the two edge sets plus `endedAt`, so there is no attribute to
carry and no owner ruling outstanding. The blocker is kept below as the record of why the derivation is the shape
that shipped.

⛔ **The carrier is not yet expressible, and that is a measured blocker — not a detail.** The role is written as an
edge ATTRIBUTE above, and the structural-edge lane has no attribute carrier at this head:
`Projection.create_edge(source_id, target_id, predicate)` takes no property parameter and no `**kwargs`
(`projection/edges.py:3126`, pinned by `tests/test_references_boundary_5213.py`), the journal descriptor refuses to
carry one (`sdk.py::_record_structural_edge` — *"NO `direction`/`confidence`/`weight`/`label`/`batch_id`: these
edges carry no relationship properties"*), and the only edge-attribute writer in the tree is the operator-less
`IMPL`/`NAND` direct edge (`sdk.py:37570`, `SET r += $attrs`), whose relation is epistemic — forbidden here by §4
and invariant 7. So the participation edge's **predicate** can be declared and made replay-durable today, but its
**role attribute** needs a real carrier (write → descriptor → replay fold → record `relation` column), which is an
engine change the harmonisation issue deliberately does not take. The three substitute shapes each fail on the
model's own terms: three role predicates cannot express the sequence (an option weighed and then selected is two
parallel edges between one pair, and neither is the current state); a reified participation node is a new kind
(#14910); and a free-form `role` string is exactly the free text #14910 forbids. ~~**This is the one item on the
decision path that needs an owner ruling on the carrier** — see §10.3.~~ ✅ **Resolved (#15147): the role needs no
carrier at all** — it is derived from the two edge sets plus `endedAt`, so nothing is written and no owner ruling is
outstanding (§10.3).

**Durability — two separate requirements, and the second is the one that bites:**

1. The edge must ride the **record-carried** structural path (`sdk.link_entities` → `create_edge`), so
   `rebuild_all` replays it. ⚠️ `projection/entities.py:4858-4860` records an asymmetry: `rebuild_all` replays
   `DirectEdgeCreated` since #8499, but the `apply()`-based engine does not — verify the participation edge lands
   on the replaying leg.
2. **A new predicate is silently unjournaled until it is classified by hand.**
   `projection/edges.py:1274-1285` — *"adding a predicate to either mint must classify it here, by hand"*. So
   whichever predicate §10 chooses must be added to `RECORD_CARRIED_STRUCTURAL_RELS` with the drift test updated
   in the same change, or the participation is live-only and the decision's whole "what did we weigh" answer
   dies at the next rebuild.

**Completeness is the clean-data rule that matters:**

> A **concluded** decision must enumerate the option set it weighed. A genuine one-option decision is witnessed
> by the single `selectedIn` edge that names that option (§6);
> a concluded decision with zero `selectedIn` edges needs at least one `consideredIn` edge, because otherwise
> nothing records what it weighed and "what did we reject" is unanswerable — indistinguishable from "we weighed
> nothing". (A decision that ended without concluding — called off, or replaced before it concluded — may
> legitimately have no option edges.)

---

## 4. Reasons never hang off the decision

`docs/ONTOLOGY.md` §2: *"The graph says 'this state is based on these reasons' — **never** 'this decision was
made because of these reasons'."*

This design respects §2 only if stated as a rule:

> **The decision records the menu and the winner. It is not a node that arguments support, and criteria are not
> attached to it.** No `IMPL`/`NAND` edge may claim that a claim supports a decision, or that a decision was
> caused by a claim. Arguments **and criteria** attach to the **options** (state); the decision records what was
> on the table and what was picked.

"Why is this the state?" is therefore answered by walking the state's own arguments — §2's intent exactly — plus
the reading from the decision that produced it.

---

## 5. Ranking is a scenario: read-only, available for the whole decision

**EP persists.** It writes node posteriors (`ep.py:657`, `SET n.confidence`) and edge message state, and later
runs *consume* those messages (`ep.py:1411`, `:2797`, reset at `:2743`). So making drafts part of the committed
calculation is not a switch — it would (a) change search ordering, which reads stored confidence as
`graph_boost` (`ranking.py:9`), (b) leak into the *next* run through saved messages, and (c) contaminate any
other decision in flight.

**So ranking is a scenario:**

1. take the committed neighbourhood the decision touches, **plus that decision's drafts**;
2. **hold the boundary still** — everything outside keeps the confidence it has (deciding something does not
   change the rest of the business);
3. compute; return a number per option;
4. **write nothing** — no posterior, no edge message.

A scenario with one fork and no merge. Nothing later (branching, merging, permission-by-commit) is precluded;
all of it is a superset.

**The scenario is a query, available throughout the decision.** Deciding is iterative — analyse, add data,
recompute, research, recompute — so "where does it stand now?" must be answerable at any point while the
decision is open. It should not recompute on every read: reuse the last result until something in that
decision's neighbourhood changes (the same idea as `ep_dirty`, scoped to the decision).

**Why not split `draft` into "scorable" and "influential":** it changes a permission primitive, needs
belief-propagation work on back-messages, and still would not solve persistence. Rejected.

---

## 6. The reading: the close-time record

At close, write **one reading per option** — the number that was on screen. A reading is an ordinary Event
carrying `value` + `unit` + as-of (`startedAt`) + `:Source`, linked to what it measures; readings **append**, and
a correction is a new reading rather than an edit. That is the shape the measurement design defines and
`tortoise/goal_judgement.py` reads (`latest_readings`, `readingAsOf`).

⚠️ Two halves of that shape are not yet clean, and the close-time writer inherits both: measurement-plan §3 row 1
is 🟡 — *"`:Source` provenance ⛔ — `create_event` cannot set it"*, so a sourced reading needs a second
`link_source_to_entity` write (#11081 wave 5); and row 2 is ⛔ — **nothing retires a superseded reading**, and
at the time of writing an Event `status` was unwritable outright, so the supersession half had no mechanism at all
(#11825, which made a marked Event honoured by EP, is CLOSED but was no longer reachable through a status write;
see §1.1's cost list). **Superseded (#15147): the Event `status` write now exists** (see the banner); whether a
reading is retired in practice is a separate, still-open question, so row 2 stays ⛔.

**And the shipped writer takes the narrower option.** `decision_readings.close_readings` keys on the selection
list, so a concluded-without-choosing decision (`endedAt` set, `live`, zero `selectedIn` edges) gets **no** close
reading today — it returns `reason: "ended without a selection"`. The obligation above stands as the design; the
writer has not caught up (recorded here, not hidden).

The reading carries **its basis** — which state the calculation stood on. A stored EP number and a freshly
computed one are otherwise indistinguishable once written, and an audit trail of undated numbers has no discount
for staleness.

**What persists per decision — four things, and nothing else:**

1. the decision event (start and end);
2. its menu and selection as edges — `consideredIn` (the menu) and `selectedIn` (the selection, zero or more); the
   `considered` / `selected` / `rejected` roles are derived from them and **never stored**;
3. the readings (the numbers at close);
4. optionally, a **divergence note** (below).

**How "why was X picked?" is answered:** walk X's own arguments in the connected graph, plus the reading from
that decision. Stated limitation, not hidden: the **numbers are pinned**, the **shape of the argument is read as
it stands today** — if something in that neighbourhood was later superseded, the claim's then-version is
reachable through the supersession chain, but the exact set of edges and weights is not fully reconstructible.
Freezing that shape is the snapshot, deliberately deferred (§9).

**Divergence.** The reasoning may disagree with the decision — a user can decide against the recommendation, and
that is a fact worth keeping. The decision carries an **optional note** recording why, when someone wants to say.
It is the only free text in the record: the *reasons* stay on the options, never as prose on the decision.

**A decision that ends without concluding writes no winner and no *required* close reading** — called off, or
replaced before it concluded. If it ended after weighing, per-option readings for what had been weighed are
allowed but not required. The close reading is mandatory only for a **concluded** decision — `endedAt` set with a
concluding word (`live`, or `superseded` **after concluding**) — including one that concluded without choosing
(zero `selectedIn` edges).

---

## 7. Reads

- **Drafts are included by default** in search and reads, **marked as draft**. If an agent's own candidates are
  invisible, the system looks broken — a real AX failure, and drafts are legitimate content.
- **Ranking reads committed confidence only.** Scenario numbers never enter `n.confidence`, so drafts cannot
  silently inflate ordering.

---

## 8. Invariants, each testable

1. A scenario **never writes** — assert no node posterior and no edge message changes across a scenario run.
2. Ranking reads **committed** confidence; a scenario number never appears in `n.confidence`.
3. `live` never implies `selected` — the participation edge is the record of what happened *in this decision* —
   **and for a concluded decision the selection is exactly its `selected` participations**: its `selectedIn`
   edges, zero of which means *concluded without choosing*; a one-option decision records its option as a
   `selectedIn` edge like any other selection. Open records, and records that ended without ever
   concluding (called off, or replaced before concluding), carry no selection edge; a concluded decision that is
   later superseded keeps its selection.
4. Rejection is answered only decision-scoped; no global "rejected" flag exists on any entity.
5. A **narrow concluded-decision read** — the *"we decided something"* population of this invariant — returns R
   iff `endedAt` is set **and** R carries at least one `selectedIn` edge; a record that ended without choosing —
   called off, replaced before concluding, or concluded without choosing — is excluded.
   `decision_lifecycle.concluded_decisions` implements this read. It is **not** the broad state rule in the
   banner: a `live` record with `endedAt` set is a concluded decision even with zero `selectedIn` edges.
6. A **concluded** decision carries at least one `consideredIn` edge — a selection writes the menu edge when it is
   missing (`ONTOLOGY.md` §3.9), so a one-option decision's option carries both edges. Each choice is one `selectedIn`
   edge, and zero choices is *concluded without choosing*. A decision that ended without ever concluding (called
   off, or replaced before concluding) carries no selection edge; a concluded decision that is later superseded
   keeps its selection.
7. No `IMPL`/`NAND` edge targets a decision event (§4).
8. A `deprecated` **or `superseded`** decision event is returned **unconditionally by the by-name Event read**,
and by search **when the caller asks for ended records** — never dropped by a hard filter. (Hiding is the
caller's option, per lifecycle model §2: there is no visibility axis on the record. `superseded` matters here
because the second OVERRIDES in §1.1 exists precisely to make a replaced decision findable *as replaced*.)

---

## 9. Deferred, deliberately

- **The fork / git model** — branching the graph, multiple persisted scenarios, merge-as-permission. Deferred
  pending customer need; the scenario above is its first slice and does not preclude it.
- **Priority** — weight, direction, and whether "our priorities" is a queryable thing (lifecycle model §9). Its
  own issue. Kano's must-be / performance / attractive decay (an ambition becomes an expectation) is the best
  candidate semantics found; not designed.
- **Persisted snapshots of the argument shape.**
- **Surface exposure** of scenario EP (§10.2).

---

## 10. Open decisions — ALL THREE SETTLED (#15147, 2026-12-04)

1. **Borrowing — SETTLED: stored numbers with a recorded basis.** A scenario starts from the stored
   committed numbers and records which state it stood on (`basis`). A fresh committed calculation first
   is slower and buys a currency the reading cannot keep (confidence is overwritten, never versioned), so
   the audit trail would be no better for it; the basis marker is what makes a stale number
   *distinguishable* rather than invisible (§6).
2. **Surface approval — SETTLED, and the ring-fence runs both ways.** Exposing draft-inclusive EP on the
   public confidence surface is a surface change under the MCP/SDK rule (#4282), and
   `sdk.py:42116-42117` still states *"there is no `include_draft` escape hatch on this surface"*. The
   what-if contract therefore needs its own decision-scoped **read-only** surface (S9) — and ⛔ **it cannot
   be a mode of a persisting tool**: `tortoise_check_confidence` persists (`recompute=True` writes), so a
   non-writing contract cannot live on it. That pair is the argument S9's approval row has to make, and
   it is why the surface is a separate tool rather than a flag.
3. **The participation predicate — SETTLED: purpose-built, NOT an overload of `participatesIn`.**
   `participatesIn` is `Subject → Event` and means `schema:attendee` (ONTOLOGY §3.6), and the event write
   path mints it automatically from the event's participant list — reusing it would say an option
   *attended* the decision and would let that writer mint these edges itself. The comparison agrees this is
   a new binary relation and not a `participatesIn` variant: the W3C n-ary-relations note's Use Case 1
   (*"a relation that we thought was binary, really needs a further argument"*) is our shape, and Neo4j's
   modelling guidance sanctions a role carried as a relationship property. ✅ **Resolved (#15147), and it was a
   CARRIER question, not a predicate question**: the role attribute has no write/journal/replay path (§3 above,
   measured), so the shipped answer is that it needs **no carrier at all** — the role is derived from the
   `consideredIn`/`selectedIn` edges plus `endedAt`. No owner ruling is outstanding. The
   model above is what the derivation preserves — option domain → decision range, per-decision, closed set
   `considered` / `selected` / `rejected`, never global.

---

## 11. Dependencies

| what | state |
|---|---|
| **#7860** — `indicator` → core Object kind | **landed** 2026-12-03 (PR #15118, merge `ddc0a4d351`). Nothing blocks on it. |
| **#11927** — a kind can declare what state a change produces | **landed** 2026-12-03 (PR #15119, merge `5ab9f09aec`). |
| **#13100 / S7** | **reversed by #15147** — §1.1. The point-at-#13100 note is #15147 S1; #11824 is closed and holds nothing. |
| **lifecycle model §9** — priority | the second issue; out of scope here. |

## 12. Verification notes

⚠️ **This section is a dated snapshot** (checked at `origin/main` `5ab9f09aec`), kept as the record. Four of its
checks were reversed by #15147 — read the banner and §1.1 for the shipped state: `_EVENT_LIFECYCLE_STATE_REFUSAL`
no longer refuses the `status` **key** on an `:Event` (the word is still held to the four, and a decision to the
state table; the constant survives only as the `outdated` refusal); `ONTOLOGY.md` §4.5
**does** declare an Event `status` field (on the props lane; there is **no** Event state fold);
`consistency._STATUS_COMPARED_LABELS` **includes** `Event`; and `search_engine._STATUS_FILTERED_LABELS`
**includes** `Event`.

Checked at `origin/main` `5ab9f09aec`: `_EVENT_LIFECYCLE_STATE_REFUSAL` (`live.py:847`, raised `:1192`, `:1211`);
`planned_occurrence.py` header; `_live_only(..., include_draft)` (`ep.py:1425-1428`); `include_draft` withheld on
the public surface (`sdk.py:42116-42117`); `SET n.confidence` (`ep.py:657`) and persisted messages (`:1411`,
`:2797`, reset `:2743`); `graph_boost` reads stored confidence (`ranking.py:9`); `PIPELINE_OUTCOMES =
("won","lost","withdrawn","completed")` (`pipeline.py:57`), so "abandoned" is **not** an outcome — abandonment is
the `deprecated` word; `WorkItem`/`Project` core subclasses with `dev:issue`/`dev:epic` as the pack subclasses
(`ONTOLOGY.md:1213-1215`, `:1507`); `measuredBy`/`hasTarget` (§8, `:1429-1465`); reading shape (measurement plan
§3 rows 1-2 — 🟡 and ⛔ respectively; `goal_judgement.py` reads the shape); the predicate-set member rows
(`projection/edges.py:720` in `_VALID_EDGE_PREDICATES`, `:1287` in `RECORD_CARRIED_STRUCTURAL_RELS`, and the
by-hand classification rule at `:1274-1285`); `ONTOLOGY.md` §4.5 — *"carries no projection-owned state … no
Event `status` field and no Event state fold"*; `consistency._STATUS_COMPARED_LABELS = Object/Subject`
(`consistency.py:2007`); `search_engine._STATUS_FILTERED_LABELS = Point/Object/Subject` (`search_engine.py:148`).

⚠️ One claim from an earlier review is **wrong and must not be repeated**: that `create_edge` is unjournaled. It
is record-carried (`RECORD_CARRIED_STRUCTURAL_RELS`, `relation_write.py:39`; `rebuild_all` replays
`DirectEdgeCreated` since #8499, `projection/entities.py:4860`). The real caveats are the leg asymmetry
(`projection/entities.py:4858-4860`) and the by-hand classification of a new predicate (§3).

### 12.1 Re-verified by the harmonisation change (#15147 S11/S12), 2026-12-04

Everything §12 states above was re-read, and two facts are ADDED because the change depends on them:

- **The pack amendment is DONE, and it is a re-declaration, not a migration.**
  `packs/product-strategy/manifest.yaml` declares `jobToBeDone` / `useCase` / `userJourney` /
  `valueProposition` as `objectKinds` and declares **no** `pointKinds` at all. Their stored
  `pointKind: product-strategy:<k>` Points are NOT rewritten; they stay readable, and a NEW point of
  those kinds is refused (the compiled closed vocabulary, and `_POINT_KINDS_REMOVED` in
  `domain_loader.py` — the #7848 `requirement` precedent). The `productDelivery` chain is therefore an
  OBJECT chain, which is why every graph rule now reads both labels (§11's `requirement` pattern,
  applied to the other three steps).
- **The structural-edge lane has NO attribute carrier** — §3's ⛔ block. `create_edge` takes no property
  parameter (`projection/edges.py:3126`, pinned by `tests/test_references_boundary_5213.py`),
  `_record_structural_edge` declines to journal one (`sdk.py`), and `SET r += $attrs` exists only on the
  operator-less `IMPL`/`NAND` direct edge (`sdk.py:37570`). ~~**This is the one item §10.3 cannot settle
  on its own**: it needs an owner ruling on the carrier before the role can be written.~~ ✅ **The measurement
  stands; the ruling it seemed to require does not** — the role is derived from the `consideredIn`/`selectedIn`
  edges plus `endedAt` (`decide_wiring.participation_roles`), so nothing is written and no carrier is needed.

## 13. What this implies on the tracker — all three resolved to #15147

1. **#15147 — the decision lifecycle and its options.** Carries the §1.1 `OVERRIDES` (S1), the event
   lifecycle (S2/S3), the participation predicate (S4), the harmonisation of the skill, `decide.py`,
   `ONTOLOGY.md` and the packs (S5, S11), the served write and read contracts (S6/S7), the scenario (S8)
   and the read-only ranking surface (S9), and the readings at close (S10). **It is the home of this note,
   and it is where `governingAgreement` points.**
2. **The pack fix rides in that issue** (S11), settled: the four `product-strategy` option/state kinds are
   objectKinds. One consequence worth naming: their stored Points keep the old `pointKind` and are READ as
   the state kind from then on — a re-declaration, not a migration (the #7848 `requirement` pattern).
3. **Later:** priority (§9); the fork.
