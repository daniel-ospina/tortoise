---
title: "Support drift — what moves when the evidence moves under a commitment, and what we say about it"
type: engineering
domain: platform
doc_status: draft
created: 2026-11-30
subjects.team: epistemic-team
aboutSubjects: Tortoise memory graph
aboutObjects: SUPPORT-DRIFT.md, support drift, commitment support, consequence chain, EP propagation, threshold-changes log
---

# Support drift — what moves when the evidence moves under a commitment

> **Implementation scope, 2027-01-01** · [Owner decision on #14404](https://github.com/daniel-ospina/tortoise/issues/14404#issuecomment-8292925665)
>
> The decision model in [Ontology §4.5](../ONTOLOGY.md) supersedes the lifecycle and menu assumptions in this draft.
> A live decision records the options it considered and selected. Its existing `decisionReading` rows
> supply the first comparison. There is no extra event at selection. Missing or incompatible readings
> leave a gap. A refresh never reconstructs an earlier score from today's evidence.
>
> After a completed refresh, compare the same menu against the latest retained movement for those
> readings, falling back to the close readings. Changes within solver tolerance are ignored.
> A tied lead has no unique leader. Only a change between two unique leaders counts as a flip.
> [CommitmentSupportMoved](../event-catalog.md) records changes without rewriting the choice.
> The evidence IDs identify inputs touched by the refresh, without claiming a unique cause.
> Only unrestricted callers can poll these global comparisons. Webhooks skip them.
> Notification policy and the Attention Stream reader remain separate work.
>
> **This document was merged as `DECISION-REVERSAL.md` on 2026-12-01, and its subject was stated wrongly.**
> It called the phenomenon a *decision reversal*, which asserts that **the decision changed**. A decision is an
> act by a person or an agent, taken on a date, and it never changes. What changes is **the evidence behind it**.
> The two are not two decisions disagreeing; they are **an act** and **a reading of its support**.
>
> The correction matters beyond wording. People and agents routinely decide *against* what the evidence favours —
> they weigh timing, relationships, appetite and things this graph does not hold. So *"your decision disagrees
> with your evidence"* is the **normal** state, not an anomaly, and a product built on that sentence would be
> wrong most of the time and would read as the tool scolding you. The only honest claim is the narrow one:
> **the support for this has moved since you committed** — and, while every reading today
> carries `since_basis: "first-observation"`, the honest form is *"since we first observed it"* (§4.5.1).
>
> The file was renamed to match its real subject. The old path is recorded here, and the rename is relayed on
> `#14404` — so a lane or a reader holding the old path finds the right document. ⚠️ No stub file exists at the old
> path, so an inbound **link** to it still 404s; the record here is a pointer for a reader, not a redirect.

**Status:** design record. **No code in this change.** It answers `#14404`'s design question and the
owner's framing of it (the connection between *decisions → options → confidence-threshold changes*),
**inside the scope the owner set on that issue**: the delta computation and the **passive log** are what this
document designs, and the subscription record is **reused, not designed** (its `types` selector already
points at event types, so it points at these; §4.4). The notification product is design-partner work and is
**not designed in this document** (§8.1).

**The owner's requirement, verbatim (`#14404`, 2026-11-23):**

> *"we need EP to be run (not sure how often is feasible/affordable but we need it so then we can have
> thresholds for key nodes trigger notifications/webhooks so the system is learning and letting you know
> it has learnt e.g. a decision (event) favoured option A over B but then new data leads to confidence (EP)
> favouring B, so the user should know). That behaviour is the end goal of Tortoise."*

**The scope ruling that governs this document, verbatim (owner comment, `#14404`, 2026-11-23 —
*"Owner refinements … these supersede the corresponding sections above"*):**

> *"it should be mostly about changes in confidence for objects/subjects. Points can matter but objects
> matter more for notifications. The idea is ultimately to have the notification as an optional thing. So
> like 'subscribe' or 'activate' so then it's tracked and notification is proactive. There could also be
> more passive notifications like a threshold changes log that's consulted on-demand. The UX+workflow of
> this will likely need some design-partners to work through it. We just want to have the foundations
> ready."*
>
> ⚠️ **Scope discipline:** … this issue builds only the **foundations** — the decision-level/Object-level
> delta computation, the subscription record, and the log. Do **not** design the notification product
> here; and do not widen what gets notified before a design partner has used the log. … This is the
> low-risk half and **should ship first**, because it needs no relevance judgement.

**So this document designs the delta and the log, and stops at the log.** §4's materiality rule is a
**classification on a log line**, not a gate on an interruption — the log records everything material and
labels it, so that no relevance judgement is being made on the owner's behalf before a design partner has
used it. §8 names the interrupt path as deliberately unbuilt.

---

## §0 — The answer in ten lines

1. **A commitment has no support state in this model, and it must never get one.** A commitment is an act that
   already happened — a decision (`:Event`, no lifecycle, §1(g)), a planned feature, a goal, an architecture
   choice. Nothing on it moves when the evidence moves.
2. **What moves is EP, along the chain that supports it** — the beliefs at the far end, and through them the
   `posterior_alpha`/`posterior_beta` of everything they support. **Propagation is already the engine's job**;
   this design adds no mechanism.
3. Therefore support drift **is not a stored fact**. It is a **computed comparison** — *what the commitment
   rests on now* against *what it rested on when it was committed* — and it must stay computed.
4. **The general shape is a chain, not a pair of options.** *segment loses confidence → the painpoint it
   explained loses confidence → the feature that addressed it loses confidence → the architecture choice that
   served it loses confidence.* Choosing between A and B is one case of that; it is not the definition (§2.5).
5. **Q2: ADOPT the computed support reading. Do NOT adapt the ontology.** An **adoption**, not a reopen:
   §3.3 runs the contradiction test row by row and crosses none of the six governing rulings.
6. **The primary surface is the read, not a notification** (§4.5): any read of a commitment carries its current
   support and what moved (as §4.5.1 proposes — whether it arrives automatically on every read or only on
   request is **open**, §4.5.6 items 2–3). That reaches the agent at the moment it acts, which is where the value is. A log and
   an alert are secondary views over the same reading.
7. Support movement is also emitted as **a new event type on the existing `:GraphEvent` stream**, carrying the
   commitment, the chain link that moved, both readings, and the evidence — which is what makes the on-demand
   log a read of the stream rather than a second store.
8. **The attach point is the event and the read**, never the commitment node — and §4's rule is a
   **classification with numbers** on each line (`P(new > old) ≥ 0.90`, `Δmean ≥ 0.05`, `ep_state` +
   `effective_n` per link), not a filter that decides what a customer is told.
9. **Annulment, supersession and support drift are three different things** (§5). Annulment **as a state** is
   unrepresentable, by ruling (`#13100`). ⚠️ The record can still be **destroyed** (`delete_knowledge` resolves
   an `:Event` by `eventId` and `_delete_entity` runs `DETACH DELETE`) — deletion is not annulment, and §5 states
   the difference rather than claiming the record is undeletable.
10. The design needs **no new kind, no new semantics word, no new predicate, no MCP tool, no SDK method**.
    It needs one reader, two event types, and two entries in `sdk._GRAPH_EVENT_TYPES` — a **tenant-visible
    surface widening needing the owner's approval** (§3.3(f), §8.11), not housekeeping. ⚠️ **And its honest
    limit, measured:** on the one real corpus we have, the commitments exist **as Points, not as Events**, part
    of the reasoning layer sits at exactly `Beta(1,1)` **over zero evidence** while reporting `ep_state:
    "measured"`, and **whether the chain is even written** — a customer segment linked to a painpoint linked to
    a feature — is **unmeasured** (§2.6). That last one decides whether this design can work at all.

---

## §1 — The governing rulings, quoted, and what each forbids

Read these before any proposal below. **Every one survives this design untouched**; §3.3 checks them row by
row.

**(a) Decisions are Events, not Objects — the ruling.**

> *"**State-centric alignment (2026-08-12, option B):** … `decision`/`humanApproval` are TIMELINE kinds →
> Event nodes (eventKind `decision`/`humanApproval`)"* — `docs/ONTOLOGY.md` §5
>
> *"**State-centric model (core hypothesis, 2026-08-12 — the graph stores STATE, not decisions):** …
> **Events** — what happened, for context: occurrences AND the **decision-as-event** (eventKind `decision`,
> aboutObject → the object(s) it resolved). The graph says *"this state is based on these reasons"* — never
> *"this decision was made because of these reasons"*. The decision dimension stays queryable as a timeline
> (events), but decisions are NOT first-class Points."* — §2

**(b) `option`, `criterion`, `evidence` are not kinds.** The point-kind vocabulary is `statement` plus legacy
write kinds; the object-kind and event-kind vocabularies are closed lists (`docs/ONTOLOGY.md` §5). There is no `option` kind in
any of them, and *"extraction emits `statement` only"*.

**(c) `IMPL`/`NAND` are how competition is expressed, not how a selection is recorded.** `docs/ONTOLOGY.md` §3.1: `IMPL` —
*"A supports/implies B"*; `NAND` —
*"A contradicts B (logically mutual …)"*; `mutuallyExclusive` records `<->`, `refutes` records `->` (the
directed attack, #753). ⚠️ **Neither operator encodes a selection** — that is the gap §3.4 names, and the
ranking is an `argmax` **read** of EP's output (§2.3), not something the edges store.

(d) **`dream.py` is EP recompute — its own docstring, verbatim:**

> *"The Dreamer reuses the landed fast-path selector (_bfs_select_operators) and the batch-I/O EP engine
> (TortoiseEP). It is the Tortoise analogue of memory consolidation / sleep consolidation: not answering a
> query, keeping the graph honest after batch writes."*

So the sweep is *consolidation* in the sleep-analogy sense and that word is right for it. What it must not
become is a **dedup/merge** pass: `#14691`'s T1/T2 work is a different lane, and the flip detector below
is a **reader that runs after** the write-back, writing no belief and no merge.

**(e) AX — a change is declared, a re-spelling is silent** (`docs/ax/ax-principles.md` Rule 1, `#10183`). ⚠️
the principle is **two-sided**, and this design only claims one side: Rule 1 requires format-only normalisation
(*"re-spelling the same value"*, e.g. `2024-3-1` → `2024-03-01`) to be **silent**, and requires
*meaning-supplying* changes to be echoed. So AX does not say "never silent" — it says do not report an
**unknown as a known**. That is the half the design leans on: a first sighting must not read as a change
(§6's `baseline: true`), and an observation must be declared as one (§6). ⚠️ The **silent** class is
thereby a constraint on the design too, not just context: a detector that emitted a line because an option was
re-spelled would put a receipt on something Rule 1 says to absorb silently — which is why §4.2's trigger is a
changed **value**, not a changed write.

**(f) No MCP/SDK surface change without Daniel's approval.**

**And the two facts the answer falls out of:**

**(g) An `:Event` has no lifecycle, and the write door refuses one.** From `tortoise/live.py`, the one
refusal sentence every door imports:

> *"an :Event is a dated fact and carries NO lifecycle (#13100 / S7: the approved model, §8 — `there is no
> third case`). A thing that has not happened yet is not an event. … To record a correction, write a NEW
> :Event — a dated fact is corrected by a later fact, never by a status flip on an earlier one."*

and `ONTOLOGY.md` §4.5:

> *"**An Event is a dated fact — it carries no projection-owned state.** An Event records *that something
> happened*. The current state of the thing it concerns lives on the Object (or Subject) it names, never on
> the Event: the projection declares **no Event `status` field and no Event state fold** — a later Event
> does not rewrite an earlier one."*

**(h) EP crosses all four labels, so an Event is epistemic — but that is the *occurrence's* belief, not the
*choice*.**

> *"**Point→Event operators propagate EP under the #7813 ruling — confidence crosses all four labels, so an
> Event target is epistemic (§8 OVERRIDES); decision semantics remain on the Event timeline, and decisions
> stay non-first-class Points.**"* — §2

`EPISTEMIC_LABELS = ("Point", "Subject", "Object", "Event")` (`tortoise/live.py`) and the dream write-back
sweeps all four (`epistemic_label_queries`) — so a decision Event *can* hold a posterior. **That posterior
is the confidence that the decision happened.** It says nothing about whether the option it picked is the
right one. Conflating the two is the most likely way to get this design wrong, so §2 keeps them apart by
name.

---

## §2 — Q1: what support drift *is* in this ontology

### 2.1 The three-layer decomposition, spelled out

A decision-shaped commitment in this model is **three things stored in three different places**, and only one can move:

| # | What | Where it lives | Mutable? |
|---|---|---|---|
| **1** | **The occurrence** — *this decision happened, at this time, by these people* | `:Event {eventKind: "decision"}`, with `startedAt`/`endedAt` (valid time) and `capturedAt` (transaction time) | **No.** No lifecycle, no status, no rewrite (§1(g)) |
| **2** | **The option set** — *the alternatives it ranged over* | the decision Event's `about*` edges to epistemic nodes — `:Point` (via `aboutPoint`) or `:Object` (via `aboutObject`), and `:Subject` via `aboutSubject` — see §2.4 for why this role, not the other one. ⚠️ **`:Event` is NOT available as an option label**: `aboutEvent` runs `Point → Event` and its row states *"Event is a target only — Events don't describe other Events"*, so an option that happens to be an Event has no predicate that can carry it | Membership changes only by writing a new fact; a ranking over a changed set is not comparable to the old ranking (§4.2) |
| **3** | **The belief about each option** — *how much the evidence currently supports it* | `posterior_alpha` / `posterior_beta` on each option node, and `msg_alpha`/`msg_beta` on the `IMPL`/`NAND` operator edges among them | **Yes — and this is the only thing that moves** |

`confidence` on a node is *"EP's OUTPUT, not an input"* (ONTOLOGY §2, "Structural vs Epistemic Edges") — it
is overwritten on every run. `ep_state` says which *kind* of number it is: `measured` | `baseline` |
`absent` (`#11702`, `tortoise/search_engine.py`).

### 2.2 So what exactly moved? — the corpus, read back

`#14592`'s graph is the only measured case we have, and its numbers are the argument. Every figure
below is from `docs/evidence/14592-operating-model-validation/out/census.json`, quoted by node id:

| node | content | mean | variance | `evidence` | `contention` |
|---|---|---|---|---|---|
| `pt_f0a2b965092…` | We choose ColdPath Logistics as our delivery partner | **0.5000** | 0.04895 | `impl_count 6` | 0.0 |
| `pt_29d962a168e…` | ColdPath Logistics offers a 9pm cutoff that meets the morning restaurant slots | **0.5000** | 0.083333 | `0/0/0` | 0.0 |
| `pt_69fc4a12cc2…` | NordicFreight's 6pm cutoff still cannot make our morning restaurant slots | **0.5000** | 0.083333 | `0/0/0` | 0.0 |
| `pt_dffe3b5e729…` | We believed ColdPath Logistics was a viable delivery partner for our chilled wholesale routes | **0.5000** | 0.083333 | `nand_count 2` | **1.0** |
| `pt_9af28546e85…` | The cold-chain audit failed ColdPath Logistics last week | **0.3294** | 0.073855 | `nand_count 1` | **1.0** |
| `pt_9a75c36123b…` | We revert to NordicFreight as our delivery partner and stop using ColdPath Logistics | **0.4622** | 0.067128 | `impl_count 2` | 0.0 |

⛔ **The column is `contention`, not the `contested` flag, and that substitution is itself a finding.**
*Every* row above carries `contested: true` — including the four whose `contention` is 0.0. `REPORT.md`
records it directly: *"`contested: true` on **every** statement including uncontested ones — the flag does
not discriminate."* So a classification that keyed on the **flag** would tick for 6 of 6 rows on this corpus.
The design therefore reads the **`contention` number** and never the boolean — see §4.2.

⛔ **And `variance` is NOT a substitute, which is the subtle half.** Three rows sit at exactly
`Beta(1,1)` variance (0.083333) — **two** of them carrying `evidence 0/0/0` and the third carrying
`nand_count 2` — and *every* row above is above `get_contested_claims`' default `variance_threshold = 0.04`
(0.04895, 0.083333, 0.083333, 0.083333, 0.073855, 0.067128). So a variance threshold ticks **6 of 6** here
and ranks the two least-informed nodes as the *most* contested — the same defect as the boolean, one level
down. `variance` is therefore **reported on the line and never thresholded** (§4.2).

Three things this table establishes, and they are load-bearing:

1. **The decision nodes are Points, not decision Events.** `pt_f0a2b965…` and `pt_9a75c361…` are
   `pointKind: "statement"`; the turn records beside them are `doc-01_t7` / `doc-05_t5` with
   `pointKind: "event"` and ids that are literally session-turn keys. **Whether any of the graph's 13
   Events carries `eventKind: "decision"` is NOT established** — see §3.1 absence 3; what *is* established
   is that every decision *record* this run surfaced is a Point.
2. **`mean == 0.5` does not mean "no evidence".** `pt_f0a2b965…` sits at exactly 0.5000 with **six** `IMPL`
   inputs, and the artifact reports both of that node's numbers under two different questions — `impl_count: 6`
   on the **ep block** (`census.json`), and **8 relationship rows, all `mechanism: "IMPL"`, across 6 distinct
   operators** on the **expansion** (`census3.json` → `expand_doc01_decision`). Both are true of the same node:
   the row count exceeds the operator count because two `MITIGATES`-bearing operators are returned once per
   endpoint. Meanwhile its variance is *narrower* than `Beta(1,1)`'s — so it has evidence, and it still lands
   on the fence. `pt_29d962a168e…`/`pt_69fc4a12cc2…` sit at 0.5000 with variance **0.083333 = exactly
   `Beta(1,1)`** and `evidence 0/0/0` — no evidence at all. **A rule keyed on the mean cannot tell those apart**,
   which is why §4 reads `ep_state` and `effective_n` beside every mean and never ranks on the mean alone.
3. **The movement is visible in the belief, not in a status.** The belief the choice rested on
   (`pt_dffe3b5e729…`) carries contention **1.0** with **two** `NAND` partners; the refuting claim
   (`pt_9af28546…`) sits at 0.3294 with contention 1.0 — the lowest mean **in this six-row set**; the
   revert's own Point lands at 0.4622. ⚠️ **That superlative is scoped to the table on purpose**: the
   corpus holds other nodes at the same 0.3294 (`pt_df53bd5a3b…`, and the second `NAND` partner
   `pt_b44d17132b…` this document names in §7 step 6 at confidence 0.329383), so *"the only node below the
   fence"* is **not** a true statement about the graph — only about these six. **Nothing anywhere records
   "decision X reversed".** That is the gap, and it is a gap in *statement*, not in *representation*.

⚠️ **Two corpus readings are policy-derived, not measured**, and are labelled so they are not taken as
evidence: the stored operator rows carry `mechanism: "NAND"` with `predicate: ""` and an
*inspect-relative* `direction: "incoming"`, so the `refutes` / `->` reading comes from the extraction NAND
direction policy (`docs/ONTOLOGY.md` §3.1), not from the artifact.

### 2.3 The statement must be computed — and that is the design, not a workaround

There is no node in this model whose value is *"the option this decision prefers"*. The decision's
`about*` edges say *which options it ranged over*; the ranking over them is a **read**:

```text
stance(D, t) = argmax over { o ∈ options(D) : ep_state(o) == "measured" ∧ effective_n(o) > 2 } of mean(posterior_o(t))
```

This is the shape the ontology already prescribes for state confidence:

> *"State confidence is derived at read time from the attached Points' EP confidence (§11) — never stored
> independently on the Object."* — §2

**Support drift is `stance(D, now) ≠ stance(D, last observation)`** — and *not*
`stance ≠ the resolution`. §2.4 is where the owner's actual question lives.

### 2.4 **Resolution** vs **stance** — the distinction the design must never merge

* **The resolution** — *what was decided, at time T.* A historical act. Immutable.
* **The stance** — *what the belief currently favours.* Derived. Moves with evidence.

> **Support drift is `stance_now` differing from the stance at the last observation. The decision's resolution
> is untouched, so the decision is not annulled — it is simply no longer what the logic supports.**

That the decision is not annulled **falls out of §1(g)** rather than being imposed: an Event cannot be annulled,
so *"the decision was right when it was made and the belief has since moved"* is the **only** shape the model
can express. ⚠️ *"Not annulling the decision"* is **this document's** name for that property, not a phrase
from an owner artifact — no issue in the tracker contains the word "annul" (searched `#14404`'s body and
comments and the repo); the recorded basis is `#13100`'s ruling that a dated fact is corrected by a later
fact, never by a status flip.

**⚠️ Which role does `aboutObject` play? Resolved here, because the ontology says two things.** ONTOLOGY §2
glosses the decision Event's `aboutObject` as *"the object(s) it resolved"*; §3.2's authoritative edge table
says `aboutObject` means *"What Object this describes"*. They are not the same claim, and §3.4's `R1` is
only non-duplicative under one of them. **This document takes `docs/ONTOLOGY.md` §3.2's reading** (`about*` = what the decision
*describes*, i.e. the alternatives it ranged over), and gives three reasons:

1. `docs/ONTOLOGY.md` §3.2 is the **edge table**; its §2 parenthetical is a gloss inside a narrative paragraph.
2. The family is explicitly **content-only** where it has been tested: *"`aboutEvent` is content-only
   (#1417): the edge means 'this Point describes this Event' — never 'this Point was produced by this
   Event'."* A "resolved" reading of `aboutObject` would be the same defect one label over.
3. The extraction prompt already targets this reading — `"decisions -> events[] (eventKind decision,
   about_entities = options)"` (`tortoise/sdk.py`) — and `aboutEntities` is documented as the legacy
   property that *"→ per-type `about*` edges"*.

⇒ **Consequence, stated rather than buried: the resolution has no structural home in this model**, and
`R1` (§3.4) does **not** duplicate `about*` — `about*` cannot say *which* of the described options won. If a
later lane prefers §2's gloss, then the **option set** becomes the thing with no home and `R1`'s cost must
be re-derived for that role instead. Either way one of the two roles is unrepresented, and this document
picks the one the delta computation needs.

---

### 2.5 The general shape: a **chain**, not a pair of options

§2.1–§2.4 were written around *"we chose A over B"*. **That is one case of the pattern, not the pattern.** The
general statement, and the one that carries the product's value:

> A **commitment** is something the business has already acted on. It rests on a **chain of beliefs**. The beliefs
> move. The commitment does not. Nobody looks.

The owner's own example (`#14404`, comment 7320432203), and it is a better statement of what Tortoise is for than "option A vs option B":

```text
customer segment loses confidence      (new interviews: the segment is smaller than we thought)
        ↓ supports
painpoint for that segment loses confidence   (if the segment shrank, so does the problem's size)
        ↓ supports
feature addressing that painpoint loses confidence   (its whole justification was the painpoint)
        ↓ supports
architecture decision weakens        (we chose the architecture BECAUSE that feature was coming)
```

**Every arrow is already an `IMPL`, and confidence already propagates along it** — that is what the belief engine
does (`#7813`: confidence crosses `:Point`, `:Subject`, `:Object`, `:Event`). So when the far end of the chain
weakens, the confidence of everything downstream falls **automatically**. There is no mechanism to invent.

What is missing is exactly two things, and neither is a new mechanism:

1. **The chain has to be written.** If a customer segment is not linked to the painpoint, and the painpoint to the
   feature, the fall cannot travel — the feature's confidence stays where it was and nothing looks wrong.
2. **Nobody compares "what it rests on now" against "what it rested on when we committed".** That comparison is
   the whole product.

#### 2.5.1 ⛔ The three preconditions for the chain to propagate at all — **measured, not assumed**

*"The confidence falls automatically"* is true **only** when all three of these hold. They are stated because each
one can silently defeat the chain, and a silently-defeated chain is this feature's worst failure mode: the reading
says *"nothing moved"* while the business changed.

1. **Neither end may be ENDED — or DRAFT.** A node whose status is in the terminal vocabulary (`superseded`,
   `retracted`, …), or whose `outdated` is set, or `isClosed`, or whose `pipelineSlot` is terminal, is **dead for
   EP** — and the mechanism is worse than exclusion: `ep.py`'s own comment says *"a flag-dead input shows status
   'live' but is **EP-dead**"*, and the consequence is not one uniform "dropped": the strip can skip the factor
   (`degenerate` when it leaves fewer than two inputs of a factor that had at least two, or `source_stripped`
   when the dead node held a non-mutual operator's source slot — recorded in `_last_skipped_factors` **and**
   logged as a warning that names the ending), or leave it to **run** on its survivors (a strip leaving two or
   more, **except** when the stripped node held the `idx:0` slot of a non-mutual operator — the `source_stripped`
   arm above is tested FIRST and wins, `ep.py:2349-2352` against the `elif` at `ep.py:2370`, which is why the source
   says *"a **bidirectional** operator that merely DEGRADES (3+ inputs → 2) … still runs"*, `ep.py:1407-1409`), with
   **no record and no log line at all**. (Below two inputs,
   nothing is priced either way — `_update_factor` returns.) ⛔ **Draft is the same silence arriving through a
   second condition rather than an ending**: the participation test is `not is_terminal and (status != "draft" or
   include_draft) and not is_operator_shaped` (`ep.py:2308-2310`) with `include_draft` defaulting to `False`
   (`ep.py:1977`), so a **draft** input degenerates a 2-input operator exactly as a terminal one does — and draft
   is precisely the state an extraction write produces (`#14934`). ⛔ **And on a direct edge the loss is total:**
   the endpoint is filtered out in Cypher (`_live_only`, `ep.py:2005-2008`, applied as a WHERE predicate at
   `ep.py:2102`), so nothing is logged, nothing is recorded, and the edge is never returned — a stronger silence
   than the operator path, which is why the reading must report the finding rather than infer health from the
   absence of a record. ⛔ **And for an ENDED OPERATOR there is no strip to record at all, one stage earlier than the
   case above:** Batch 1's discovery `WHERE` drops it (`live_o`, `ep.py:2005`, `ep.py:2024-2028`) before any
   factor is assembled, so it never enters `op_info`, Batch 2 never reads its inputs (`WHERE o.id IN $ids`,
   `ep.py:2246-2248`), no `degenerate` or `source_stripped` branch is reached, and there is **no
   `_last_skipped_factors` record and no warning**. ⚠️ **An ended TARGET is NOT that case, and this item must not
   claim it is:** Batch 1's `live_c` filters an *(operator, affected-claim) pair* — an ended claim never reaches
   `$ids` at all (`ep.py:1480-1484`) — while Batch 2 re-reads **every** input of a discovered operator with **no
   status predicate** (`epistemic_disjunction` is label-only, `ep.py:2246-2253`), deliberately, so the strip can
   name the ending; it is then stripped in Python (`ep.py:2308-2310`). What differs is *where* the ending is
   named — and it is named **only when its operator is discovered at all**: an ended target of a discovered
   operator reaches the strip and is named — `degenerate` when the strip leaves fewer than two participants
   (`ep.py:2370`), `source_stripped` when it held a directional operator's `idx:0` slot (`ep.py:2349-2352`) —
   **with** a warning. ⛔ **But an operator whose only affected claim is the ended one is never discovered**
   (Batch 1 gates the pair on `live_c`, `ep.py:2024-2028`; Batch 2 reads only *discovered* operators,
   `ep.py:2265`), so that target's ending reaches no strip and is named **nowhere** — the same silence as the
   ended-operator case, and the affected-set BFS cannot traverse the dead node either. And an
   ended target whose strip leaves two or more participants is exactly as silent as the operator case (the
   paragraph above). **Among operator-mediated factors, an ending reaches the strip only when its operator is
   discovered; otherwise it is named nowhere** — and a direct edge's ended endpoint reaches no strip either,
   which is the *stronger* silence
   described above, not a weaker one. So the propagation does not
   merely stop — **it stops silently, and the node keeps reporting a plausible status**. ⛔ **This bites the case
   that matters most:** the commitment-state family this
   model gives lifecycle to (`strategy`/`plan`/`goal`/`target`) is the family whose nodes **go EP-dead once
   ended** — so a dead **operator** in the middle of a chain freezes the fall with no record at all, and a
   superseded **goal** freezes it too, recorded as `degenerate` only when its strip leaves fewer than two
   participants (the paragraph above). ⚠️ **Narrowing it to these kinds would
   be wrong in the other direction too:** the vocabulary this arm applies is the **Point** family's
   (`ep.py:2292-2295`, `live.py:97-98`), so a `retracted`/`superseded` `:Point` input is equally EP-dead — the
   check must read the ending axes on **every** node in the chain, not on the Objects alone. A reader must therefore
   treat *"an ended node sits in this chain"* as a **finding** (`basis: "unknown-chain"`), never as *"nothing
   moved"*.
2. **The arrow must be wired as the SOURCE, and must flow the right way.** An `IMPL` is operator-mediated and
   **directional**: `(source)-[:INPUT {idx:0}]->(op:Point {is_operator:true})-[:IMPL]->(target)`. Inputs are
   ordered by `idx`, so `input_ids[0]` **is** the source — a segment wired at any other index is not refused, it is
   simply a **target**, and the forward message then originates from whatever sits at `idx 0`. What *is* refused is
   the repair: when the `idx:0` end is stripped (draft, terminal, or operator-shaped), the direction is **not**
   bidirectional, and **every** input edge carries an `idx`, the `source_stripped` guard drops the whole factor
   rather than renumber a live target into the source slot and invert the arrow (`ep.py:2348-2369`). ⛔ **All
   three qualifiers are load-bearing.** A mutual `<->` operator — `IMPL`'s absent-direction default, the shape a
   bare `sdk._create_operator("IMPL", src, targets)` writes (`create_operator` is **retired** on the SDK surface —
   `sdk_retired.py:249` → `link_entities` — and the private writer, `sdk.py:29358-29362`, is what actually lands
   it) — has no direction to invert and simply renumbers 2-of-3 live
   inputs: it runs, with **no record at all**. And **one** legacy `idx`-less input edge stands the guard down
   entirely, so the factor RUNS with a survivor renumbered into the source slot (`audit.py`'s measured note: 3
   confidences, no skip record) — the silent inversion the guard exists to prevent, on exactly the pre-existing
   graphs this section addresses. ⛔ **And the `direction` token must itself carry the chain**, because its two
   remaining values are the strongest silences here: `-` contributes **nothing** — not even a skipped-factor record
   — (`ep.py:1186-1196`, `live.py:1571`), and `<-` swaps the slots so flow runs `idx 1 → idx 0`. Both are reachable
   from an ordinary extraction write: `_direction_from_semantics` maps the neutral `related` / `transacts` to `-`
   and `produces` to `<-` (`sdk.py:32494-32512`). Finally a **direct** `:Object`→`:Object` `IMPL` edge needs no
   operator at all — it is a binary factor of its own (`ep.py:2050-2063`), provided both endpoints are
   non-operators with `op_type IS NULL` (the strict `_non_op` predicate, `ep.py:2087-2088`) and both are live. So
   *"I linked them"* is not sufficient — and it is not uniformly insufficient either: **an operator-mediated link
   must be the operator's `source_id` with a `direction` that carries the chain, while a direct link has no source
   slot to pin at all — its direction comes from the edge and defaults to bidirectional.**
3. **Level-matching is symmetric in the potential but direction-gated in the message.** `phi_impl =
   exp(-w·(c_a − c_b)²)` pulls the target toward the source's **level** — which §3.5 already uses to explain why a
   `Beta(1,1)` source drags a 0.9 target *down*. The factor charges **both** corners, so a strong downstream node
   also pushes a weakened upstream one back **up** — **but only where a back-message may flow**: `->` is forward
   only, `<-` backward only, `<->` and an **absent** direction both ways, `-` neither (`direction_flows`,
   `live.py:1561-1578`). So a one-way chain does **not** damp the fall from its strong end and a bidirectional one
   does; *"the feature's confidence fell"* is therefore a **measurement**, not a deduction, and **which** of the
   two you get is a property of the wiring. This is why it must be measured rather than inferred — and the
   measurement belongs to the **D4 corpus** (§2.6 item 2), **not** to §7, whose nine steps measure the
   option-ranking case only and state explicitly that the chain case is not demonstrated there.

**Each precondition carries a verdict, and two of them are different kinds of non-health.** Items 1 and 2 are
checked **first and dominate**: if either is **violated**, `basis` is `unknown-chain` and `state` is `unknown`,
whatever item
3 would say; item 3's report is emitted only when both are clean. ⛔ **The overlap is the ordinary case, not an
edge one** — item 1's own example (a superseded `goal`) sits on a chain whose arrows are one-way extraction
defaults (item 3's case), so a rule without a precedence order loses whichever requirement the implementer checked
second.

The verdicts, and why each is not the healthy one: **items 1 or 2 → `basis: "unknown-chain"`**, because the
reading cannot name the link that should have moved — either no factor ran at all, or propagation ran **without**
the dead input (the runs-on-survivors arm), or into the **wrong slot** — a link wired below the source slot, or a
`<-` link, whose flow runs `idx 1 → idx 0`. **Item 3 → `basis:
"partial"` with a populated `masked[]`**: the numbers *were* taken, so reporting them as healthy (`measured`) is
precisely the false sentence, and the masked links must be named rather than implied.

⛔ **A fully defeated chain emits no `CommitmentSupportMoved` line at all**, and that is a property of §4.2's
recording rule rather than of this section: a line is written only when the sweep produced a **change**, and a chain
in which **no factor ran at all** produces none. Giving such a chain a log line is a change to §4.2's recording
rule, not a wording fix. ⚠️ **But "no factor ran" is NOT the same as "item 1 or 2 is violated":** the
runs-on-survivors arm and the wrong-slot arm both move a number, so they *do* emit a line — and because items 1–2
dominate item 3, that line's `basis` is `unknown-chain`, not `partial`. `partial` is the narrower case: every link
was read and items 1–2 are both clean, and only item 3's back-message was masked.

The unit of the product is therefore **`(commitment, the link in its chain that moved)`** — not *"option B now
leads"*. Same machinery, much larger surface: it applies to features, goals, architectures, vendors, plans and
requirements, not only to choices between named alternatives.

### 2.6 The two unmeasured facts that decide whether this can work at all

Stated here rather than discovered in the middle of a build:

| # | question | why it decides the design | state |
|---|---|---|---|
| **1** | Do commitments carry a usable *"when we committed"* date in real graphs? | *"It has moved since"* is unsayable without a baseline. `validFrom` exists (`docs/ONTOLOGY.md` §4.7) but is written by the date-carrying paths only — **a plan or roadmap item's date is unmeasured** | **unmeasured** — **NOT blocking**: without it the reading is taken as `since_basis: "first-observation"` (§4.5.1), and only the stronger "since you committed" sentence is lost |
| **2** | Is the **chain** actually written — segment → painpoint → feature? | If extraction does not emit those `IMPL` links, the fall cannot propagate and the feature case is unbuildable **regardless of this design**. §7 **cannot** measure it on the corpus we have — see the right-hand column; a chain corpus is the follow-up | **unmeasured** — and the `#14592` corpus has no segment or painpoint at all, so a **new corpus** is required |

⚠️ **Both are measurements, not design choices, and neither is expensive to take.** A *no* on **item 2** leaves
this document correct and **blocked**: the next issue is an **extraction** issue, not this one. A *no* on **item 1**
does **not** block — §4.5.1 takes the reading as `since_basis: "first-observation"` — it removes only the
commitment-time sentence. Writing
the design as though both were true is how a lane spends a month building a reader over a chain nobody wrote.

---

## §3 — Q2: do we adapt the ontology? **No — adopt the computed decision-state.**

### 3.1 What already exists

| capability | where | state |
|---|---|---|
| EP propagation over all four labels | `tortoise/ep.py`, `EPISTEMIC_LABELS` (`tortoise/live.py`) | exists |
| scheduled incremental sweep + budget | `tortoise/dream.py` (`TORTOISE_DREAM_WINDOW_BUDGET`) | exists |
| dirty flag driving the sweep | `ep_dirty` / `ep_dirty_at`, persisted by `TortoiseSDK._mark_dirty` (`tortoise/sdk.py`) | exists |
| belief write-back **journaled** | `tortoise/ingest.py::_JOURNALED_BELIEF_TYPES = ("ConfidenceChanged", "EdgeMessageChanged")` | exists — **JSONL journal only** |
| durability of the beliefs themselves | `posterior_alpha`/`posterior_beta` are graph properties, re-derivable by `rebuild_all` | exists |
| the graph event store + its emit gate | `_emit_event` writes a `:GraphEvent` row only when `type_ in sdk._GRAPH_EVENT_TYPES` (or `PointRevised` under `TORTOISE_CHANGE_FEED`) — `sdk.py` | exists |
| pull cursor over a durable stream | `event_store.read_after(proj, after_seq, types=…)` | exists |
| push delivery + retry + receipts | `tortoise/webhook_delivery.py`; subscriptions filter by event **type** (`_validated_types` → `shared_state.events.event_types()`) | exists |
| three-valued belief presence | `search_engine.ep_state` — `measured` / `baseline` / `absent` (`#11702`) | exists |
| pairwise-Beta quadrature on `[0,1]` | `tortoise/quadrature.py::gauss_jacobi_01` / `tilted_moments` / `phi_nand` / `phi_impl` | exists |
| one entity's belief + why | `GET /v1/entities/{id}/belief` (`#14592` Phase A) | exists |

Three measured absences that shape the design:

1. **`ConfidenceChanged` never reaches the graph event store.** `hosted_api.py::_belief_changes_reach_the_graph_store`
   says it in the code's own words: *"``ConfidenceChanged`` is in NEITHER [arm], so no `:GraphEvent` row of
   that type can exist"*. So **the causal history of a belief is journal-only**, and a hosted graph without
   a journal has no per-point history at all. ⇒ the delta's baseline must be **the detector's own previous
   event payload**, not a journal replay.
2. **No decision-level event exists**, and `GET /v1/entities/{id}/belief` discloses it — the quote below is
   **verbatim**, and it names the phasing type by its own name, not this document's: ⚠️ `hosted_api`'s docstring
   says ``PreferenceFlipped``; **this document proposes `CommitmentSupportMoved`**, so the docstring must be
   updated in the same change that lands the type (otherwise a verifier greps the new name, finds only the old,
   and reads this evidence as fabricated). *"The delta, and a
   decision-level ``PreferenceFlipped`` event, are Phase C and are NOT claimed here."* This document is that
   Phase C's design, narrowed by the owner's scope ruling.
3. **The `#14592` tool surface could not read the Events**, so `eventKind` is unestablished. `list_knowledge`'s
   kinds are `claim, source, source_reliability, batch, namespace, topic, diary` — no `event`; the run's
   `tortoise_search(entity_type="event")` returned an **empty result with `ok: true`** while
   `graph_overview.taxonomy` reported **13 Events**. This document does **not** read that empty as "zero
   Events" — an empty indistinguishable from a failure is `BOUNDED-OPERATION-CONTRACT`'s own refusal class.
   It reads as **"unmeasured"**, and §7 step 2 is the measurement.

### 3.2 The recommendation

> **ADOPT — a derived decision state.** One **reader** over EP + the decision's option set, run once per
> sweep, writing **two event types** onto the existing `:GraphEvent` stream. Nothing is added to the
> ontology; nothing is stored on the decision; no kind, no semantics word, no predicate, no tool. The
> on-demand log (§4.1) is then a **read of that stream**, so the foundations the owner named — delta
> computation, log — are one mechanism, and the subscription record can point at the same types later.

Why derived rather than stored:

* A stored stance would be a **second belief mechanism** beside EP, wrong the moment a sweep ran without
  updating it — the failure the model already refuses for `Object.status` (*"status is a fold cache over
  the events — never the truth itself"*, `docs/ONTOLOGY.md` §2).
* A stored stance on the **decision Event** is forbidden outright by §1(g): *"a later Event does not rewrite
  an earlier one."*
* A stored stance on a **new node** is a new kind — crosses ruling (b) — and buys nothing a read does not.
* The only thing that must persist is **"what the ranking was when we last looked"**, and the append-only
  stream is the substrate for it (§6).

### 3.3 The contradiction test, row by row — **adoption, not reopen**

| ruling | crossed? | why |
|---|---|---|
| **(a)** decisions are Events, not Objects | **No** | Nothing is added to the decision node. The design *reads* its `about*` edges (§2.4). No re-modelling in either direction, so nothing to reopen. |
| **(b)** `option`/`criterion`/`evidence` are not kinds | **No** | `option` stays whatever kind the writer gave it (here: a `statement` Point). Being "an option of D" is **membership in D's `about*` set** — a relation, not a type. `criterion` = a reason Point. `evidence` = a Point or a `:Source`. No vocabulary grows. |
| **(c)** `IMPL`/`NAND` are how competition is expressed, not a recorded selection | **No — and one tempting shortcut is declined (§3.5)** | Competition among options stays on `IMPL`/`NAND`. The ranking is an `argmax` **read** of EP's output, not a new mechanism. |
| **(d)** `dream.py` is EP recompute, not dedup | **No** | The detector is a **reader that runs after** the write-back. It writes no belief, no dedup, no consolidation. `#14691` T1/T2 untouched. |
| **(e)** AX — a change is declared, a re-spelling is silent (`docs/ax/ax-principles.md` Rule 1) | **No — and it binds the design three times: twice in its *declared* half, once in its *silent* half** | (1) the first sighting of a decision carries `baseline: true` and must **never** read as a change; (2) every line carries the classification inputs it was judged under, so a reader sees *why* it is labelled — never a bare "your decision changed"; (3) the **silent** half is a constraint too: §4.2's trigger is a changed **value**, not a changed write, so a re-spelled option cannot produce a receipt Rule 1 says to absorb silently. |
| **(f)** no MCP/SDK surface change without approval | ⚠️ **Bites — and this is the one row that needs the owner, stated plainly** | No tool, no SDK method. **But the two types must be added to `sdk._GRAPH_EVENT_TYPES`**: `_emit_event` appends a `:GraphEvent` row only when `type_ in _GRAPH_EVENT_TYPES`, while `shared_state.events.register_event_type` alone feeds only the **read** catalog — so a type registered but absent from the frozenset emits **nothing** and the detector is silently dead, indistinguishable from "nothing moved". ⛔ **And that frozenset is not private in effect.** It is mirrored to tenants: `hosted_api._graph_event_types()` publishes it as **`recordedEventTypes`** on `GET /v1/entities/{id}/belief`, and `webhook_delivery._validated_types` validates subscription types against `shared_state.events.event_types()`, so the two types also become **admissible subscription filters and `poll_events(types=…)` filters**. `hosted_api` already records the rule this engages: *"emitting a new type into the change feed every tenant reads is a decision with its own owner, not something a Phase-A read may do on its own."* ⇒ **this design requires Daniel's approval as an additive, tenant-visible widening (two new `recordedEventTypes` entries, two new admissible filter values) — recorded on `#14404`, not assumed here** ([relay comment](https://github.com/daniel-ospina/tortoise/issues/14404#issuecomment-7290401174); ⚠️ that comment names the types by their **pre-rename** names — the correction is in [the type-rename relay](https://github.com/daniel-ospina/tortoise/issues/14404#issuecomment-7320516985), and the names this design lands are `CommitmentSupportMoved` and `CommitmentSupportObserved`). The doc's own standard for a REST addition (§4.4) applies to this too. |

⛔ **One recorded line this row departs from, named rather than left to a reader to notice.**
`#14404`'s own `CONTRADICTION TEST` row (a) reads: *"⛔ **no MCP/SDK surface change** without Daniel's
approval — a new event kind on the existing stream is not a surface change; a new *tool* would be."* ⚠️ **Two
different "(a)"s live in this document: §3.3's table row (a) is *decisions are Events*; the one below is
`#14404`'s contradiction-test row (a), written `#14404 CT(a)` from here on.** `#14404 CT(a)` is about the
**MCP/SDK surface in the narrow sense** — tools and methods — and this design indeed
changes neither, so it does not contradict `#14404 CT(a)` *as written*. It also does not authorise the frozenset edit:
`#14404 CT(a)` was written before the change-feed analysis above existed, and it does not address the tenant mirror at
all. This document therefore treats `#14404 CT(a)` as **not reaching** the frozenset, and says so here so that a lane
reading the issue cannot take the edit as pre-authorised.

> **OVERRIDES:** `#14404` row (a)'s *"a new event kind on the existing stream is not a surface change"* —
> the frozenset is mirrored to tenants as `recordedEventTypes` and makes the two types admissible
> subscription/`poll_events` filter values, so the edit is a tenant-visible widening whose approval
> belongs to the owner; a lane must not read (a) as pre-authorising it. The *tool/method* half of (a)
> stands untouched.

**Verdict: adoption. There is no row where a reopen should be argued.** The one place a genuine ontology
addition would be needed is §3.4 — and this design deliberately does not need it.

### 3.4 The gap `IMPL`/`NAND` cannot close — named precisely, **not** adopted

Ruling (c) fixes **how** preference is expressed — `IMPL` ("A supports/implies B") and `NAND` ("A
contradicts B") — and says nothing about **which option was selected**. ⚠️ No recorded ruling demands that
this gap be *named*; that discipline is this document's own, and it is followed here because the gap is
load-bearing for §3.4's routes. Naming it:

**What exists** expresses *the option set* (the decision's `about*` edges, §2.4) and *the competition*
(`IMPL` supports, `NAND` excludes). **What does not exist** is *which option the decision selected* — the
resolution. That is a distinct fact from both, and neither `IMPL` (a belief coupling) nor `NAND` (an
exclusion) asserts a history.

Three routes, **all deliberately deferred**:

| route | what it costs | verdict |
|---|---|---|
| **R1 — one structural predicate** `(:Event:decision)-[:selected]->(:Option)` | A new predicate in `docs/ONTOLOGY.md` §3.2's table. **Not** a kind, **not** an `IMPL`/`NAND` change, **not** an epistemic edge. | Defer. Cheapest *correct* home; not needed for the delta or the log. |
| **R2 — the Event's `object_name` / `object_type`** (*"What was acted on / produced"*, `docs/ONTOLOGY.md` §4.5) | Zero addition — the fields exist. | **Populated, but for a different job** — and *measured*, not assumed: `object_name` is a caller-supplied parameter of `api.add_event`, and `ingest.py` passes **`object_name=source_id` with `object_type="Document"`** on the `sessionCaptured` event it writes (`tortoise/ingest.py:1361-1366`), so **on that path** the field means *"which Document this capture came from"*. ⚠️ **Not a family-wide fact**: `TortoiseSDK._capture_session` (`tortoise/sdk.py:19553`, mint at `:19931`) mints the same `sessionCaptured` kind with **no** `object_name`, so the field is populated by *one writer*, not by the kind. ⚠️ It is the **private** name — `sdk.capture_session` is retired and raises (`tortoise/sdk_retired.py:191`), the same `AttributeError` class §7 step 4 warns about for `sdk.dream`. What is true of every writer so far is the negative: it never means *"which option the decision selected"*. On a `decision` Event it is **unmeasured** — §3.1 absence 3 is that the run could not read the Events at all — so R2 is not "free", it is "already spoken for, and inconsistently". |
| **R3 — parse the decision text** | Zero schema cost. | **Rejected outright.** This is the `#8175` class: a gate that read prose and had to be *deleted*. The fleet's standing wording for why (from the agent instructions, **not** from `#8175` itself): *"a probability that only the caller can interpret is not a mechanical answer."* |

**🔴 §8.2 says "no new predicate", and R1 is a new predicate — so the honest statement is: R1 is a *future*
option, costed and deferred, not something this design uses.** Nothing in §4–§7 depends on it: the delta
compares **stance against the previous stance**, not stance against the resolution; the resolution only
enriches a line (*"and this decision's recorded choice is no longer what the logic supports"*), which the
event shape carries as an **optional field, omitted when unknown** (§6). An omitted optional field is honest;
a guessed one is not.

### 3.5 The shortcut this design declines, and why it matters technically

The tempting zero-schema way to store the resolution is an `IMPL` operator from the decision Event to the
chosen option — since `#7813` makes `Event → Point` `IMPL` legal and EP-priced. **It is wrong, and the reason
is arithmetic.** `tortoise/quadrature.py`:

> *"`phi_impl = exp(-w * (ca - cb)^2)`: difference (level-matching) coupling — the target is pulled toward
> the source's LEVEL, so a strong source raises a weak target AND a weakened source's damage cascades
> downstream (#855)."*

An `IMPL` from a `Beta(1,1)` decision Event to an option would pull that option's posterior **toward 0.5** —
injecting *the fact that we chose it* as evidence *that it is good*, which is the reasoning the model forbids
(*"never 'this decision was made because of these reasons'"*). The `#531` `humanApproval` pattern already
solved the adjacent version by making its fan-out **unidirectional** — *"deliberately unidirectional so claim
weakness never back-propagates into the approval"* — but unidirectionality stops the *back*-pressure; it does
not stop a 0.5 source from dragging a 0.9 target down. **So the resolution, when it is eventually stored, must
be a structural edge outside every belief path — `R1`, not `IMPL`.**

---

## §4 — Q3: the attach point, and the materiality rule as a **log classification**

### 4.1 The attach point — and what the log is

**The event, and only the event — for what gets written.** (The read surface is §4.5.) Not the decision node (immutable, §1(g)); not the option edge (it carries
EP message state, which is machinery, not a statement); not a new node (a kind, ruling (b)). It is also the
only attach point the rails can see: `webhook_delivery._validated_types` filters by event **type**, and
`event_store.read_after(types=…)` pages by type.

**The log is then not a second store.** It is *the stream, filtered to decision-relevant types, consulted
on demand* — which is why the owner could call it *"the low-risk half"* that *"needs no relevance judgement"*:
the judgement has not been made at write time; the reader makes it, or a later design partner's UX does.

### 4.2 What the log RECORDS (no threshold), and what it LABELS (the numbers)

Designing a *filter* here would be designing the notification product by the back door. So the split is:

**Recording rule — inclusive, no relevance judgement.** A commitment produces a log line whenever the sweep
produced a **change** in at least one of its options' stored posterior pair — or, for a **chain**, in at least
one link's `mean` against the baseline (§6). (A change means *the value
differs*, not *the value is large* — a `Beta(1,1)` option produces no change and therefore no line, which is
the only filtering, and it is arithmetic rather than judgement.) Membership changes in the option set produce
a `CommitmentSupportObserved` re-baseline instead of a delta (§4.4, §6).

**Classification rule — a label on each line, all of it mechanical.**

* **`leader_flipped: true|false`** — the `argmax` over the **rankable** options changed (rankable =
  `ep_state == "measured"` **and** `effective_n > 2`). If fewer than 2 options are rankable, `leader` is
  `null` and the line says `reason: "insufficient_measured_options"` — never a fabricated leader.
* **`leader_credible: true|false`** — `P(leader_now > leader_prev) ≥ 0.90` (**provisional — the research
  rung-3 rule shape, not measured here**; §9 names what would falsify it), evaluated as
  `∫₀¹ f_B(x; a_B, b_B) · F_A(x; a_A, b_A) dx` on a Gauss–Jacobi grid from
  `quadrature.gauss_jacobi_01(n, alpha, beta)` — **its** parameter is `n`; `n_quad` is
  `tilted_moments`' parameter and is where EP's own edge projection calls it, so `n_quad=8` names the
  *convention*, not an evaluator. ⛔ **The traps below, all measured, and the "a few lines" summary is
  wrong without them** (the arithmetic is `tortoise/confidence_comparison.py`; every probability that
  appears as a **scenario expectation** in `eval/confidence-comparison/run.py` is re-proven there, with
  each expected value derived independently of that module — `0.917302148` and `0.867` by their rows,
  and `0.9544` by `non-finite-grid-large-beta`, whose reference the eval derives and then allows the
  module to refuse. ⛔ The **other** figures in this block are hand-measured illustrations and are NOT
  scenario expectations: the weight sums (`Σw = 4.186035`), the two wrong-pairing readings
  (`0.0826978`, `0.5000000`), the fixed-`n` readings (`0.500033`, `1.0000667`, `1.0003892`, `0.899949`,
  `4.7e-3` off an exact `0.0796282`, `2.1e-2`), the label-flip reading's `5.1e-5` shortfall from the bar,
  the cap-exit value (`0.9007`), the refusal set's `0.896765`, and the
  resolution-limit refusal's `1e-5` (the refused truth) and `9.99000999e-4` (its admitted neighbour). They
  are stated so the traps are legible;
  a reader who wants any of them re-derivable derives it from the recipe, not from the eval):
  **(i) the weights are UN-NORMALISED.** `gauss_jacobi_01` returns weights for the raw Beta kernel, so
  `Σw = 2^(α+β−2)·B(α,β)` — for `Beta(8.1, 1.9)` that is `Σw = 4.186035`. A plain weighted sum is **not**
  a probability: on the fixture's own pair it returns `3.84…` instead of `0.917`, and the error is
  pair-dependent, so it flips the label **both** ways (`Beta(4,4)` vs `Beta(6,2)`: naive `1.32` reads
  credible, true `0.867` is not). ⇒ **divide by `Σw`.** With that, the fixture reproduces exactly:
  `0.917302140` against `scipy.integrate.quad`'s `0.917302148`.
  **(ii) the grid and the CDF must come from DIFFERENT distributions.** `P(B > A) = ∫ f_B · F_A`, so the
  nodes must come from **`gauss_jacobi_01(n, a_B, b_B)`** and the CDF is `A`'s. Measured all four ways on
  the fixture (`A = Beta(5.4,4.6)`, `B = Beta(8.1,1.9)`), because each wrong pairing has its own signature:
  grid `B` + CDF `A` = **`0.9173021`** (correct); grid `A` + CDF `B` = **`0.0826978`** = `1 − P(B > A)` — an
  inverted verdict that still looks like a probability; grid `A` + CDF `A` = **`0.5000000`**, which is the
  giveaway rather than a plausible number, because the same distribution on both sides is `½` by symmetry.
  ⇒ the verified recipe is: `x, w = gauss_jacobi_01(n, a_B, b_B)`; `P = Σ wᵢ·F_A(xᵢ) / Σ w`, with `n`
  **refined until the value stops moving** (trap (iii) below) rather than fixed at 8.
  **(iii) a FIXED node count breaks the identities the answer must satisfy.** `n=8` is a starting point,
  not the answer: with it, two **identical** options read `0.500033` instead of `0.5` (`Beta(9,1.5)`, where
  `P(B>A) + P(A>B)` reads `1.0000667`; that deviation is not a bound either — `Beta(80,1.5)` reads
  `1.0003892`), and the error on a steep pair is not uniformly small: `candidate=Beta(3,1)` against
  `baseline=Beta(66.7574,1.9)` is off by `4.7e-3` (exact `0.0796282`), and `Beta(12,1)` against
  `Beta(300,1.2)` by `2.1e-2`. Measured label flip: `A = Beta(0.5,0.5)`
  against `B = Beta(66.7574,1.9)` reads `0.899949` at `n=8` (not credible) where the EXACT value is
  `0.9000000341…`, on the credible side of the bar by `3.4e-8` — the `n=8` error is `5.1e-5`, which the
  `4.7e-3` error above exceeds by nearly two orders of magnitude (`4.7e-3 / 5.1e-5 = 92`). ⛔ **That
  "credible" is the MATHEMATICAL truth, not the label this document's arithmetic returns**: the margin
  is `3.4e-8`, so no fixed grid earns the label by resolution and the shipped module — which refines —
  REFUSES this pair in BOTH orientations rather than asserting it (see the `1e-11` floor below, and
  §7's `P(B>A)` row). Reading the parenthetical as "the answer should have been `credible`" inverts
  the point: (iii) says a fixed `n` cannot be trusted, which is why the pair is shown to flip and then
  shown to be refused. ⇒ **double `n` until `|P(n) − P(n/2)| ≤ 1e-11`, capped at 512**, which costs a few
  hundred `betainc` calls and makes the two identities hold. ⛔ **`max_nodes` is a budget the caller may
  TIGHTEN only, floored at 33** (the coupled form: `65` for `max_nodes` and `129` for `max_inner`): the
  doubling CLAMPS at the cap, so a smaller cap makes the loop compare a grid with ITSELF and report a
  vacuous convergence — a cap below the floor raises `ValueError` rather than silently answering `None`
  for every pair it can still be asked about. ⛔ **The one pair it cannot be asked about is the symmetric
  one**: an identical-belief pair is answered `0.5` by the symmetry identity BEFORE any cap or grid is
  consulted, in BOTH forms, so no node budget can make a certainty unanswerable and the guard never
  turns a certainty into a `ValueError`. That exemption PINS the order of each form's checks — identity
  first, cap guard second — and the two forms must agree on it: the coupled form once guarded its caps
  first and raised on `((1,1),(1,1))` at `max_nodes=1`, while the independent form answered `0.5` for
  the same pair at `max_nodes=0`. Both answer `0.5` now. ⛔ **And never believe that test on the
  first few doublings.** Two consecutive estimates can both be ≈0 whose *difference* satisfies the
  test while the answer is `1e-3`: on `(3,1)` vs `(6000,3)` the `n=8` estimate is `3e-40` and `n=16`
  is `7e-12`, so the pair "converged" at `n=16` and returned a value `2e8` times too small — a step
  from nothing to nothing is not convergence. `MIN_REFINEMENTS = 3` doublings must pass first, which
  costs three extra grids and takes that pair to the true `1.4983e-3` at `n=512`.
  ⛔ **And the floor alone does not close it: a value at or below the `1e-11` scale is REFUSED, not
  reported.** The absolute test cannot see a sequence still climbing from a plateau near zero,
  because every step of that climb is itself smaller than `1e-11` — and no finite confirmation fixes
  that, since a TEMPORARY plateau satisfies even a relative confirmation. On `candidate=Beta(3,2)`
  against `baseline=Beta(N,1)`, whose truth is `12/((N+3)(N+4))` exactly, the sequence climbs
  `1.2e-151 → 7.6e-46 → 1.5e-16 → 1.4e-9 → 1.3e-8` and the floor was satisfied at `n=64` on
  `1.486618e-16` — 9e7 times too small. `tol` is the instrument's RESOLUTION: a probability that
  cannot be shown to exceed it is not reported at all, which also refuses the deeper climbs (`N=60000`
  stops at `n=64` on `1.5476e-27` for a truth of `3.33e-9`, `N=300000` at `n=64` on `2.1347e-115` for
  `1.33e-10`). ⛔ Those are the values THIS loop stops on, at `MIN_NODES * 2**MIN_REFINEMENTS` —
  `n=64`, the first order at which the `MIN_REFINEMENTS` doublings have passed. The
  `2.08e-12` and `4.8e-35` that an earlier revision of this recipe quoted are what a version spending
  one extra, FINER confirmation grid stopped on at `n=128` — history, and the `1600x` ratio is that
  pair's; do not graft either onto the current accept point. An exactly symmetric pair is still
  answered `0.5` by the identity, before any grid or cap is consulted, so the refusal never swallows a
  certainty.
  ⛔ The steep `Beta(0.5,0.5)` pair does **not**
  converge and is not assigned a residual: it refuses in BOTH orientations (no `n ≤ 512` certifies it),
  which is why the cap is paired with a refusal rather than with a number.
  **(iv) the weight sum can OVERFLOW a double, and the overflow is silent.** `Σw = 2^(α+β−2)·B(α,β)`
  leaves the double range once `α+β` passes ~1035 on a skewed belief: a `Beta(1500, 1)` posterior — an
  ordinary, well-evidenced certainty — gives `Σw = inf`, so `inf/inf` is `nan`, and a
  `min(1.0, max(0.0, x))` clamp turns that into **`0.0`**: a certainly-superior option reported as
  certainly *not* credible. ⇒ **check the weights for finiteness BEFORE any normalisation, and treat a
  non-finite grid as "this orientation is unusable", never as a value.** ⛔ Scaling on the maximum of
  `w` cannot rescue this and is NOT the remedy, however natural it reads: the RAW weights are already
  `inf` before any scaling exists (`max(w) = inf` for `Beta(1500,1)`, `Beta(1100,1)` and
  `Beta(100000,1)`), so `w / max(w)` is `inf/inf = nan`, `Σw` is `nan`, and the clamp turns it into the
  same **`0.0`** the trap describes. `Beta(1500,1)` vs `Beta(2,3)` reads `≈1` because the BASELINE
  grid survives, not because the candidate's was scaled. ⇒ **Identical beliefs are answered `0.5` from
  the symmetry identity BEFORE any weights are built**, so an overflowing grid cannot take a certainty
  hostage: `Beta(1500,1)` against itself reads `None` otherwise — "cannot tell" for an exact half.
  **(v) the high-order grids go NON-FINITE, silently.** `roots_jacobi` stops returning finite nodes
  before the cap for a large `β` (measured: first failing `n` is 310 for `(9, 991)` and 204 for
  `(2600, 2400)`), and averaging NaNs needs no error to produce a number. ⇒ **check that every grid is
  finite and treat a bad grid as "this orientation is unusable", never as a value.**
  ⛔ **And the honest corollary — the arithmetic REFUSES rather than guessing.** A fixed-order rule
  cannot resolve an integrand with an endpoint singularity (`α < 1` or `β < 1`), and refinement does not
  hide it: the sequence stops moving somewhere wrong. ⛔ **That sentence is about THIS class and must not be
  generalised to every refusal**: for cause (d) below the sequence stops moving at the RIGHT value and the
  pair is refused anyway, because the tolerance, not the integrand, was the problem. So the module evaluates the probability in **both
  orientations** — `∫ f_B·F_A` and `∫ f_A·F_B` — refines each, and requires them to be complementary
  within `1e-7`. If neither converges, or they disagree, it returns **`None`**, and `leader_credible`
  returns **`None`** with it. **A `None` label is not `false`:** `false` asserts *"the leader changed but
  the evidence is too thin"*, a different claim from *"the arithmetic cannot tell"*, and only the former
  belongs on a line. (For the `leader_flipped ∧ ¬leader_credible` case in §4.2's four cases, only a
  returned `false` may be printed.) Measured reachable pairs it refuses: `Beta(0.2,0.3)` against
  `Beta(0.1003, 30.116)` (true value `0.896765`; the earlier cap-exit returned a confident `0.9007`), and
  `Beta(1.998, 997.002)` against `Beta(0.01, 3.992)` (`0.9544`). ⛔ **A `None` has FOUR causes**, and
  three of them are not endpoint singularities — so a caller must not read a `None` as "the belief is badly
  shaped". (a) No orientation converges (`Beta(0.2,0.3)` above). (b) A sibling orientation is UNUSABLE at
  every order: `Beta(1, 1e5)` against `Beta(1, 1)` has `a+b = 1e5`, so its raw weights are `inf` (the
  `Σw` overflow below) and that orientation is refused outright, while the surviving orientation plateaus
  at exactly `1.0` (zero movement satisfies the absolute test trivially) — without the refusal the answer
  would be `0.0` against a truth of `1e-5`. (c) The probability is genuinely below the rule's resolution,
  with every parameter `≥ 1` and BOTH grids finite: `Beta(1, 1000)` against `Beta(300, 1)` has truth
  `1000·B(301,1000) = 3.9e-304` and returns `None`, where `Beta(1, 1e3)` against `Beta(1, 1)` is answered
  `9.99000999e-4` — small is not the same as unresolvable. **(d) `tol` is tighter than the rule's own
  floating-point noise floor**, with every grid finite and the estimates agreeing with each other: `Beta(0.05,
  0.5)` against a uniform baseline is exactly `E[candidate] = 0.0909090909090909`, its `n = 8` estimate is
  already exact to `2e-15`, and `DEFAULT_TOL = 1e-11` refuses it while `tol=1e-10` answers
  `0.09090909092`. ⛔ **This is the one cause whose remedy is a LOOSER `tol`**, and the opposite of
  cause (c)'s — so it must not be reported as a convergence failure: measured over a 968-pair grid — candidate `alpha`, `beta` ∈ {0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.7, 1, 2, 3, 5} x baseline `Beta(A,1)`, `A` ∈ {1, 2, 3, 4, 6, 8, 10, 20}, truth by the closed-form Beta moment, **18** pairs are refused at `DEFAULT_TOL` (17 of them with the noise-floor cause); all 18 answer at `tol=1e-10`, and **none** of the 968 is answered wrongly at either tolerance; and
  the refusal names the noise floor rather than blaming the integrand. That refusal is
  the **point**: the defect
  this section was opened for is a number that looked like a probability and was not, and a refusal is
  visible where an attenuation is not.
  ⛔ **A value sitting exactly ON the bar has no stable label.** `Beta(9,1)` against a uniform baseline is
  exactly `0.9`, and the estimator returns `0.8999999999999988`, so `≥ 0.90` reads `false`. That is
  representation error, not a defect in the integral: a decision that needs a definite answer at
  equality needs a **policy for equality** (`>` vs `≥`, or a declared deadband), not a different
  arithmetic. The eval asserts the value at that pair and deliberately does **not** assert the label.
  ⛔ **`tilted_moments` does NOT evaluate this integral** — it returns
  φ-**coupled** moments of both nodes, which is §7 step 6's *other* form; the independence integral is
  **new code** (a few lines: grid nodes, `betainc`, a weighted sum). `scipy.special.betainc` is reachable
  through `tortoise/heavy_imports.py::import_scipy_special()` — the same helper that supplies
  `roots_jacobi`. ⇒ **No new dependency and no new model call; the integration is new code, not existing
  code.** ⚠️ **A guard on the inputs comes with it:** `roots_jacobi` raises for `α ≤ 0` or `β ≤ 0`, and
  `_beta_mean` answers a neutral `0.5` for a degenerate pair — so a comparison called on a non-Beta pair
  either crashes or silently reports a tie. The module rejects it with a `ValueError` rather than letting
  an unrankable option read as a coin flip. (`tortoise/confidence_comparison.py`;
  `eval/confidence-comparison/run.py` derives each expected value independently of it — analytic exact
  sum, closed-form Beta moment, symmetry, tanh-sinh, 2-D brute force, metamorphic identity — and runs as
  an **on-demand eval only**, never on the merge gate.)
* **`delta_material: true|false`** — `|Δmean| ≥ 0.05` for the leading pair. **0.05 is provisional**, and
  provisional in a specific way: it must exceed the sweep-to-sweep noise floor. ⚠️ **`#14404` P2 does not
  produce that number** — P2 is cadence and cost (dirty-set size, per-point recompute time, per-sweep wall
  clock, budget consumed). The noise floor needs its own measurement: **re-sweep a static corpus N times and
  take the spread of each option's mean**, which is the measurement §7 step 9 adds. Until it exists the
  constant is declared a guess, not derived.
* **`belief: "measured" | "partly-unmeasured"`** — how many of the decision's options clear
  `ep_state=="measured" ∧ effective_n>2`. Named because of §2.2's second finding: `mean == 0.5` is not
  "no evidence", and the reader of a line must be able to tell which 0.5 they are looking at.
* **`contention: <float>`** — the leading option's `contention` **number**. ⛔ **Not the `contested`
  boolean, and not a `variance` threshold**: §2.2 measures that the flag reads `true` on 6 of 6 nodes, *and*
  that `variance` is above `get_contested_claims`' `0.04` bar on 6 of 6 — so either would make the "became
  contested" case fire on everything and mean nothing. `contention` is the number that discriminates
  (0.0/0.0/0.0/1.0/1.0/0.0 on this corpus). It rides as a field on the line, **not** as a third event type —
  one mechanism, not two.
* **`variance: <float>`** — **the leading option's** `variance`, carried beside `contention` for the same
  reason and with the same referent: it is **reported and never thresholded**. ⛔ Naming the referent is
  not pedantry: the number must be the *leader's*, because a line carrying the *moved* node's variance
  would tell a reader the leader sits above the `0.04` bar when the least-uncertain node on the line may
  not — the inversion §2.2 exists to prevent. (The moved node's own variance, if wanted, rides inside its
  `moved_by` row.)

**Read as a set, the three label fields (`leader_flipped`, `leader_credible`, `contention`) give the four cases this document derives from the owner's requirement,
without anyone having
decided who to wake up:** the leader changed credibly (`leader_flipped ∧ leader_credible`); the leader changed
but on evidence too thin to stand behind (`leader_flipped ∧ ¬leader_credible`); an option moved without changing
the leader (`¬leader_flipped`); and the leading option is contested (`contention > 0`). `variance`, `belief`, `delta_material`, `superiority` and `delta_mean` are carried for the reader and **never
decide a case** — `delta_material` above all, because a `|Δmean|` threshold read as a gate is exactly the filter
§0.8 and §4.1 forbid, and it is the constant §7 step 9 **retires or confirms**. `variance` likewise, which is reported
and never thresholded (§2.2). (`superiority` and `delta_mean` are the two payload-only fields — the numbers
`leader_credible` and `delta_material` were derived from — not bullets of their own.)

### 4.3 The noise failure mode, named

> **Alert-on-every-`ConfidenceChanged` is the failure mode.** One dream sweep emits **one `ConfidenceChanged`
> per committed point** (`dream.py::_journal_belief_writeback`), and the `#14592` graph already produced
> **120 Points and 24 operators** from five documents. A *log* of point deltas is unreadable at that size, and
> a *notification* of them is worse: one health-system study finds alert fatigue **may** lie in alerts'
> interruptive, non-critical character rather than in their **time burden** — and its numbers are small on
> **both** axes: a median of **12 alerts per provider per month** (IQR 4–34) and a median monthly dwell time of
> 49 s inpatient / 28 s outpatient (PMC6881214). ⚠️ **What that study does not test is volume as a *driver*** —
> it counts alerts and dwell time but measures no fatigue outcome at all — so it is not evidence that volume
> does not matter; the evidence that a volume-shaped filter fails is the **interruptive** character plus the
> desensitisation finding (PMC13657796), not this paper. The rule this document adopts is the one
> those two findings support and the owner's scope ruling independently requires: **do not decide at write
> time which deltas matter; record the decision-level delta with its classification and let the reader — or a
> design partner's UX — decide.**

### 4.4 The suppression branch, stated rather than left implicit

The detector is stateless and takes `leader_prev` from *the previous decision-level event for `D`*. Two cases
must be spelled out or the log is wrong in a user-visible way:

* **A minimum-interval rule between lines for the same decision** (if a policy layer ever adds one) must
  **still advance the baseline**. Otherwise a flip that already reverted fires later as fresh — a stale *"it
  has learnt"* line about a state that no longer holds. The record is written either way; a suppressed line
  carries `suppressed: true` and is the new baseline.
* **A vanished baseline is a first observation.** If the previous event cannot be read (store pruned, new
  graph), the detector emits `CommitmentSupportObserved` with `baseline: true` and **never** a flip. A missing
  baseline is not "no change" and it is not a change.
* **A vanished *leader* is the same case arrived at differently.** If `leader_prev` is no longer rankable while
  two or more options still are, there is no `P(now > prev)` to compute — so this is a `CommitmentSupportObserved`
  re-baseline too (§6), **not** the `insufficient_measured_options` delta line, which is reserved for the case
  where fewer than two options are rankable **now**. Two different states, two different event types; a reader
  keying on `poll_events(types=…)` sees one or the other.

**Where policy physically lives.** Today `:ContextSubscription` carries `types` — nothing else policy-shaped.
The minimal path here needs **no** subscription change: the classification constants live in the detector,
pinned, and the *type* is the only selector. When the owner's *"subscribe/activate"* foundation is built, the
subscription record points at the same types; adding a **policy payload** to
`POST /v1/context/subscriptions` is then an **additive REST contract change** requiring declaration and
approval **before it is made** (rulings (e)/(f)), and explicitly **not** in this design's scope.

---

### 4.5 The surface — the read is primary, and this is the product decision

**This section is the part that decides whether anyone gets value.** §4.1–§4.4 answer *"where does a change
attach"*; this answers *"where does a person or an agent meet it"*, and the three answers are not equally
important.

#### 4.5.1 Primary: the field on the read

Every read of a commitment — a feature, a plan, a goal, a vendor, a decision — carries its support (as proposed
here; whether it arrives automatically on every read or only on request is §4.5.6 item 3, the owner's choice):

```jsonc
"support": {
  "state":  "moved-against" | "moved-for" | "within-noise" | "unknown",   // DERIVED — the BAND that separates
                                                                        //   moved-for / within-noise / moved-against is
                                                                        //   NOT yet specified (an open finding on #14404;
                                                                        //   choosing one here would be a design decision,
                                                                        //   not a wording fix). The TWO non-band branches are decided:
                                                                        //   `basis: "unknown-chain"` => `state: "unknown"` (§2.5.1 forces
                                                                        //   it), and `basis: "baseline-only"` => `state: "unknown"` too
                                                                        //   (nothing was measured, so no band exists). Neither is a band.
  "since":  "2026-03-14",                      // when the commitment was made (or first observed)
  "since_basis": "commitment" | "first-observation",   // what "since" dates — see below, and it is never
                                                       //   upgraded to "commitment" after the fact
  "moved":  -0.42,                             // the change in this node's confidence since "since"
  "chain": [                                    // the link that moved, and what it moved through
    {"id": "pt_…", "label": "Object", "kind": "product-strategy:feature", "mean_then": 0.82, "mean_now": 0.31},
    {"id": "pt_…", "label": "Object", "kind": "product-strategy:customerProblem", "mean_then": 0.79, "mean_now": 0.28},
    {"id": "pt_…", "label": "Object", "kind": "product-strategy:customerSegment", "mean_then": 0.88, "mean_now": 0.22}
  ],
  "basis":  "measured" | "partial" | "baseline-only" | "unknown-chain"   // what the numbers rest on:
                                                                         //   measured      — every link in `chain[]` was read, §2.5.1 items 1
                                                                         //                   and 2 are both CLEAN, and item 3 is clean too
                                                                         //                   (no masked leg);
                                                                         //   partial       — every link was read and items 1–2 are both
                                                                         //                   clean, but at least one link's message leg was
                                                                         //                   masked (see `masked[]`, §2.5.1 item 3);
                                                                         //   baseline-only — nothing to compare: no stored baseline to diff
                                                                         //                   against (§4.4), or §2.6 **item 2** came back no
                                                                         //                   (the chain is not written — nothing to read).
                                                                         //                   ⛔ NOT "no commitment date": a missing date is
                                                                         //                   `since_basis: "first-observation"` — a reading we
                                                                         //                   DO take, and §6's own fixture is that line;
                                                                         //   unknown-chain — §2.5.1 item 1 or item 2 is VIOLATED: a dead or
                                                                         //                   draft node sits in this chain; or the link is
                                                                         //                   not wired from the source slot (`input_ids[0]`);
                                                                         //                   or it is inert (`-`) or reversed (`<-`). The moved
                                                                         //                   number is then untrustworthy EVEN WHEN a factor ran
                                                                         //                   on its survivors. Only a chain in which NO factor ran
                                                                         //                   emits no `CommitmentSupportMoved` line at all.
                                                                         //                   FORCES `state: "unknown"`, never
                                                                         //                   `within-noise` (the "nothing moved" reading
                                                                         //                   §2.5.1 forbids). A constraint on the
                                                                         //                   derivation, not the band, which stays
                                                                         //                   `#14404`'s open decision.
                                                                         //   ⛔ The four are evaluated IN THIS ORDER, first match wins, because
                                                                         //   they can overlap — a fresh graph has no stored baseline AND may
                                                                         //   hold a dead node, and `unknown-chain` must win there (a finding,
                                                                         //   never "not measured"):
                                                                         //     1. §2.5.1 item 1 or item 2 violated   => "unknown-chain"
                                                                         //     2. nothing to compare (no stored baseline, or the chain is not
                                                                         //        written — §2.6 item 2)            => "baseline-only"
                                                                         //     3. at least one back-message masked   => "partial"
                                                                         //     4. otherwise                          => "measured"
                                                                         //   `measured` and `partial` both REQUIRE a stored baseline: `chain[]`
                                                                         //   rows carry `mean_then`, so with no baseline nothing was read.
  "masked": [{"id": "pt_…", "link": "back-message"}]   // present iff `basis` is "partial": the links whose message
                                                      //   leg was masked. `link` is `back-message` (§2.5.1 item 3) and
                                                      //   nothing else: an item 1 `dead-input` or an item 2
                                                      //   `direction` mask forces `unknown-chain` (items 1–2
                                                      //   dominate), so neither can appear here.
}
```

**Why this is the primary surface and not the log.** The value at stake — this document's restatement, not a
phrase from an owner artifact — is that agents reading Tortoise should not build on the consequences of
assumptions that are no longer true. An agent builds on a read. A log it never
opens, and an alert it never receives, changes nothing about what it builds on. The field is present **whether or
not anybody subscribed to anything** — it is a property of the answer, not a message about the answer.

**Cost, stated honestly.** It is a read-time computation over the commit's chain. That is **not** free, and it is
why the numbers are carried in the read rather than recomputed per node: the chain is walked once per
sweep, and the field is a lookup.

**Baseline honesty — `since_basis` is decided here, not escalated.** `since_basis` is not a compromise; it is the
only honest form of the field, and the requirement decides it. The value asked for is *"agents don't build on the
consequences of assumptions no longer true"*. That is impossible without a reading at the moment the commitment
was made, so the baseline must be a reading taken **when the commitment was made**. `since_basis` is therefore tied
to the **emission site**, never guessed from timing: `"commitment"` **iff** the `CommitmentSupportObserved` line
was emitted by the commitment's own creation path — a trigger §6 must list — and `"first-observation"` otherwise.
⛔ **As specified today, §6's `CommitmentSupportObserved` triggers are *first sighting*, *membership change*,
*unreadable baseline* and *previous leader no longer rankable* — none of which is "when the commitment is
created"** — so until that trigger exists **every reading is `"first-observation"`**, and the schema's first value
is declared **unreachable-for-now** rather than assumed. Never infer `"commitment"` from proximity in time, and
never label the observation window "commitment": reporting movement that happened *before we ever looked* as
movement *since the commitment* is the false sentence this whole reframe exists to remove, and it is invisible to a
reader. This is a technical consequence of the requirement, it is additive, it contradicts no recorded ruling, and
the fallback is honest rather than silent.

⚠️ If the measurement in §2.6 **item 2** comes back *no* (the chain is not written), `support`
degrades to `basis: "baseline-only"` — **and it must say so rather than omit itself**, because an absent field
reads as *"support is fine"*, which is the one inference this must never license. (§2.6 **item 1** — a missing
commitment date — is NOT this case: that is `since_basis: "first-observation"`, a reading we do take.)

#### 4.5.2 Secondary: the log

*"What has moved?"*, consulted on demand — §4.1–§4.4. This is the owner's *"low-risk half"* — it *"needs no
relevance judgement"* — and it is where a human answers *"what changed since I last looked?"*.

#### 4.5.3 Tertiary, and deliberately not built: the interrupt

The owner's scope ruling on `#14404` is explicit — *do not design the notification product; do not widen what gets
notified before a design partner has used the log.* So there is no interrupt path here (§8.1). What this section
fixes is only the **precedence**, so that whoever builds it later starts from the right end: **field → log →
alert**, never alert-first.

#### 4.5.4 The one sentence the system is allowed to say

| ✗ not this | ✓ this |
|---|---|
| *"your decision was wrong"* | *"the support for this has moved since you committed"* — **only** when `since_basis: "commitment"`; under `"first-observation"` (every reading today, §4.5.1) the honest form is *"the support for this has moved since we first observed it on <since>"* |
| *"this decision reverses"* | *"the evidence behind it has weakened"* |
| *"you should have done B"* | *"the link that moved is the customer segment; the feature rests on it"* |
| silence, when there is nothing to compare (`basis: baseline-only`) | *"support: baseline-only — we have not measured this"* |
| silence, when the chain cannot carry a reading (`basis: unknown-chain`) | *"support: unknown — this chain has a link that does not carry the reading (an ended or draft node, a link not wired from the source slot, or a `-`/`<-` link), so it cannot tell you what moved"* |

**Why the left column is forbidden.** People and agents decide against their evidence routinely, on grounds this
graph does not hold — timing, relationships, appetite, a customer favour. A system that called that "wrong" would
be wrong most of the time. The right column is a **measurement about the graph**, not a judgement about the
decider, and it is the only form of the sentence that stays true when the decider had a good reason the graph
never saw.

#### 4.5.5 The agent surface — a distinct consumer, not a smaller human

An agent reads a commitment because it is **about to act on it**. It needs, in one round trip and at the moment
of use: *is this still supported, and if not, which link moved.* Two consequences for the shape:

* The field rides the read the agent already makes (§4.5.1). **Do not add a tool for this** — a new tool is a new
  MCP surface (ruling (f)) and an extra round trip for something that can be a field.
* `basis` must be present and honest, because **an agent cannot ask a follow-up question it does not know to ask.**
  A human reading `state: moved-against` may go and check; an agent will act. That asymmetry is why `baseline-only` is
  spelled out rather than inferred.

#### 4.5.6 What a design partner actually has to answer (open)

These are **not** decided here, because they are taste and workflow, and the owner has said that needs design
partners:

1. When support has moved, is the useful sentence *"this changed"* or *"here is what to reconsider"*? The second
   is advice, and advice needs to know what the reader can do about it.
2. Should the field appear **next to the commitment wherever commitments are read**, or only in a separate
   *"what changed"* view? §4.5.1 proposes the first; that is a proposal, not a decision.
3. Does an agent get the field **automatically** on every read, or only on request? Automatic keeps agents honest;
   on-request keeps the read cheap. This one has a real cost either way and the owner should choose it.

---

## §5 — Q4: what moves and what does not — support drift vs annulment vs supersession

| | a new commitment? | does the **support** move? | what the commitment entity's state is | representable today? |
|---|---|---|---|---|
| **Annulment** — *the decision never happened / is void* | no | n/a | **voided** | ⛔ **NOT representable as a state, by ruling** (§1(g): no Event lifecycle; the write door refuses a `status` on an `:Event`). ⚠️ **The record is not undeletable, and the difference matters:** `delete_knowledge` resolves an `:Event` by `eventId` and `_delete_entity` runs `DETACH DELETE` (journaled `op="delete"`) — so the one call that reaches *"the decision never happened"* is **deletion**, not annulment. Nothing in this design guards it, and nothing should pretend to: the count of surviving records is not a state, and the constraint *"not annulling the decision"* is about not flipping the decision's meaning, not about physical permanence. Naming it here so a follow-up does not read the ⛔ as a guarantee. |
| **Supersession** — *a later decision replaces it as the operative commitment* | **yes** | n/a | the prior Event **stands**; the **commitment Object** the decision bears on is superseded (`ObjectSuperseded`; commitment-state family `strategy`/`plan`/`goal`/`target` carry the lifecycle) | ✅ the mechanism exists |
| **Support drift** — *same commitment, unchanged; the evidence under it has moved* | **no** | **yes** | **unchanged** — nothing on the commitment moves, and that is the point | ⚠️ only as the **computed** reading (§2.3, §2.5) + the support field (§4.5) + the delta line (§6) |

**So: support drift is the row with no new commitment and moved support.** It is the only one of the three that
is *"the evidence changed, the decision did not"* — and the table shows why that is not a constraint on the
implementation: **annulment is the one thing the model cannot do**, so *"the act stands, its support moved"* can
only ever be the model's own shape.

⛔ **"Support drift" is not "the decision was wrong", and the row is worded to make that unmissable.** The support
may have been thin when the commitment was made, and the commitment may still have been the right call on grounds
the graph does not hold (§4.5.4). The row asserts a movement in the graph, nothing about the decider.

**⚠️ The `#14592` corpus does NOT exercise supersession, and an earlier draft of this document wrongly said
it did.** doc-05's *"we revert to NordicFreight"* is **not** a new decision Event: it is a `statement` Point
(`pt_9a75c36123b…`, mean 0.4622) plus a turn Point (`doc-05_t5`, `pointKind: "event"`) — the same Point-shape
§2.2 establishes for doc-01's decision. So the corpus carries the **support-drift** signal (a contested belief, a
refuted claim, a re-ranked option set) and carries supersession **only as prose**. The supersession row is
therefore a *model statement*, **not a demonstration**, and §7's negative control is the only place the corpus
is exercised end to end. ⚠️ **And it carries no segment / painpoint / feature chain at all**, which is why §2.6
requires a new corpus for the case this document now claims is the general one.

---

## §6 — The event shape

Two types, on the existing `:GraphEvent` stream (`{seq, ts, type, payload, event_id}`, zero relationships,
graph islands — `docs/ONTOLOGY.md`'s `:GraphEvent` parity note, `#690`/`#1088`). **Both must be added to `sdk._GRAPH_EVENT_TYPES`** (§3.3(f) — that frozenset is the emit
gate) **and** registered through `shared_state.events.register_event_type`. ⛔ **Registration is not the
un-gated half**: it is what makes the two values *admissible* (`_validated_types` validates subscription
types against `event_types()`, and `poll_events(types=…)` against the same registry), so registration and
the frozenset edit **ride the same `#14404` approval**. Neither adds an MCP tool or an SDK method. ⛔ **And the
snapshot has to ride the `**extra` kwargs, not the positional `payload`**: `_emit_event` builds the **graph** row
from `payload` (`graph_payload = payload`) and the **JSONL** line from `event.update(extra)` — and the journal
leg is skipped outright when `point`, `id` and `turns` are all absent (`"nothing meaningful to log"`). So
`payload=` on its own writes a graph row and **no journal line at all**, and `id=` on its own writes a journal
line holding an id and none of the decision fields. **`payload=` alone is graph-store-only** (the journal gate
never sees it); **`id=` alone is thin in both arms** (a `{"id": …}` graph row and an id-bearing journal line,
nothing more), which is a journal that cannot rebuild the line it recorded. **Emit with `id=` *and* the snapshot as
kwargs** (`_emit_event("CommitmentSupportMoved", id=d, options=…, policy=…)`), so the same fields land in both arms.

**`CommitmentSupportObserved`** — the **baseline**. Emitted on the *first* sighting of a commitment's support
chain, on a **membership** change, when a previously-recorded baseline cannot be read (§4.4) — and **when the
previous leader is no longer rankable**. ⚠️ That fourth trigger is the *ranking* case, and it is not the same
question as the chain-shape ones: a chain-shape trigger asks whether the thing we compare against has changed
*what it is*, while this one asks whether the comparison has a left operand at all. Both are re-baselines rather
than flips, and the next line's baseline chain depends on saying which one fired. The leader trigger is also
**not** `insufficient_measured_options`: that case is "fewer than two options are rankable **now**", whereas this
one is "two or more are rankable now but `leader_prev` is no longer among them", where no `P(now > prev)` exists
to compute (§4.4). A rule that admitted only the chain-shape triggers would leave that state emitting the wrong
event type, and two lanes would record one state two ways.
Carries the full chain snapshot and **`baseline: true`**, so no reader can mistake it for a change (AX, ruling (e)).

**`CommitmentSupportMoved`** — a **delta line**: support under a commitment moved. **The chain case and the
option-ranking case share this one type, because they are the same reading over a different topology:**

| shape of the commitment's support | what "moved" means | classification fields used |
|---|---|---|
| **a chain** (segment → painpoint → feature → decision) | some link's confidence fell (or rose) since the baseline | `moved: <float>`, `chain[]`, `basis` |
| **an option set** (we chose A over B) | the ranking changed, or an option moved without changing it | `leader_flipped`, `leader_credible`, `delta_material`, `contention` |

⛔ **Do not build two mechanisms for these.** The chain case is *"one or more links moved"*; the option case is
*"the leader among several moved"*. Both are EP propagation over `IMPL`/`NAND`, both are compared against a
baseline, and a commitment may be **both at once** (a decision whose chosen option rests on a chain) — which a
single type carries and two types would have to duplicate. The option-specific fields are simply **absent** on a
pure-chain line, and `leader_flipped` may be `true` *or* `false` on an option line (a non-leading option can move,
and §4.2 records that too, because the log is inclusive).

```jsonc
{
  "type": "CommitmentSupportMoved",
  "payload": {
    // ⛔ COMMITMENT-scoped, not decision-scoped: the chain case (§2.5) is a feature / plan / goal /
    //    vendor — an :Object — and has no eventId to put here. `label` ranges over the epistemic four.
    "commitment_id":   "<the commitment's id — `eventId` for an :Event, `id` for :Point/:Object/:Subject>",
    "commitment_node": {"label": "Object", "objectKind": "product-strategy:feature"},   // or {"label":"Event","eventKind":"decision"}
    "commitment_form": "both",    // one of: chain | options | both (§6: one type, two topologies).
                                  //   "both" here: the fixture carries a `chain[]` AND a real flip.
    "since":           "2026-03-14",
    "since_basis":     "first-observation",   // or "commitment" — §4.5.1: never claim what you cannot know
    "moved":           -0.42,
    "chain": [{"id": "pt_…", "label": "Object", "mean_then": 0.88, "mean_now": 0.22}],
    "basis":           "measured",   // one of: measured | partial | baseline-only | unknown-chain (§4.5.1; verdicts §2.5.1)
    // `masked` is OMITTED on this line — it is present iff `basis` is "partial"
    //   (§4.5.1's `masked[]`, same rule: the links whose message leg was masked,
    //   `link: "back-message"`, §2.5.1 item 3).
    "as_of":         "2026-03-05T09:14:02Z",
    "sweep_id":      "<dream pass id>",
    "baseline":      false,
    "suppressed":    false,

    // ⛔ leader_prev is gate-admissible BY CONSTRUCTION: a leader that could not be
    // ranked is recorded as null + a reason, never as a Beta(1,1) snapshot. If a
    // previously-ranked leader falls below the rankability bar, that is a
    // RE-BASELINE (CommitmentSupportObserved), not a flip.
    // ⛔ The fixture is a REAL flip: leader_prev is a DIFFERENT option from
    // leader_now, and leader_now's mean is HIGHER — a falling leader that keeps its
    // id is not a flip, and labelling one "credible" would be the false "it has
    // learnt" line §4.3 exists to prevent.
    "leader_prev": {"id": "pt_…_A", "label": "Point", "mean": 0.5400,
                    "alpha": 5.4, "beta": 4.6, "effective_n": 10.0, "ep_state": "measured"},
    "leader_now":  {"id": "pt_…_B", "label": "Point", "mean": 0.8100,
                    "alpha": 8.1, "beta": 1.9, "effective_n": 10.0, "ep_state": "measured"},
    // ⛔ These α/β pairs were CHECKED against the rule: P(B>A) = 0.917 for
    // Beta(5.4,4.6) vs Beta(8.1,1.9), so superiority/leader_credible below are what
    // the integral actually produces — not a plausible-looking pair. (A 0.54 → 0.61
    // gap gives P ≈ 0.63, i.e. NOT credible; a fixture asserting otherwise would pin a
    // classification the rule cannot emit.)

    // The classification (§4.2) — labels, not a filter.
    // ⛔ TWO fields, not one, because the two conditions are about DIFFERENT
    //    subjects and can co-occur on the same line (a sweep can both leave
    //    <2 rankable options AND emit an `op="clear"` bulk invalidation).
    //    One field would silently drop whichever fired second.
    "reason":         null,       // LINE-LEVEL: why this line cannot make its primary claim.
                                  //   null | "insufficient_measured_options" (§4.2)
                                  //   — when set, leader_now AND leader_prev are null.
                                  // ⚠️ §7 step 2's `decision_not_an_event` is NOT a value here: it
                                  //    is the outcome of a measurement on the corpus, not a payload.
                                  //    The commitment fields are COMMITMENT-scoped and take an
                                  //    `:Event`'s `eventId` or a `:Point`/`:Object` `id`; what a
                                  //    non-`:Event` decision cannot supply is an OPTION SET (the
                                  //    options are the Event's `about*` edges, §2.1 layer 2).
    "moved_by_withheld": null,    // EVIDENCE-LEVEL: why `moved_by` carries no causal word.
                                  //   TWO closed values, and neither touches the ranking —
                                  //   both leaders keep their values here:
                                  //   "edge_messages_invalidated" — an `op="clear"`
                                  //      EdgeMessageChanged could not be attributed to one edge;
                                  //   "no_journal"               — the journal-less path, where an
                                  //      evidence row has no `mean_prev` and is emitted with
                                  //      `mean_now` + `mean_prev: null` (§6 moved_by, arm 2).
    "leader_flipped":  true,
    "leader_credible": true,      // P(leader_now > leader_prev) >= 0.90
    "delta_material":  true,      // |Δmean| >= 0.05
    "contention":      1.0,       // the LEADER's contention number — not the `contested` boolean (§2.2)
    "variance":        0.0140,    // the LEADER's variance, reported and NEVER thresholded (§2.2, §4.2)
    "belief":          "partly-unmeasured",  // one option below is rankable:false
    "superiority":     0.92,      // the number leader_credible was derived from
    "delta_mean":      0.2700,

    "options": [                  // the full snapshot — the NEXT delta's baseline
      {"id": "pt_…_B", "mean": 0.8100, "effective_n": 10.0, "ep_state": "measured", "rankable": true},
      {"id": "pt_…_A", "mean": 0.5400, "effective_n": 10.0, "ep_state": "measured", "rankable": true},
      {"id": "pt_…_C", "mean": 0.5000, "effective_n":  2.0, "ep_state": "measured", "rankable": false}
    ],

    "moved_by": [                 // the "because of <evidence>" half — see the note
      // ⚠️ `role` here is POLICY-DERIVED, not measured: no journal record carries a
      //    direction word, so a line emitting it must say so (see the note below).
      {"id": "pt_9af28546…", "label": "Point", "mean_prev": 0.2667, "mean_now": 0.3294,
       "variance": 0.0739, "role": "refutes", "role_provenance": "policy",
       "operator_id": "1a2103889d1-7e8ea741b732"}
    ],

    "resolution": null,           // §3.4 — omitted/null until R1 exists. Never guessed.

    "policy": {"superiority_min": 0.90, "deadband": 0.05, "effective_n_min_exclusive": 2, "n_quad": 8}
  }
}
```

Notes that are load-bearing rather than decorative:

* **`options[]` is why the baseline can live in the stream.** `ConfidenceChanged` is not in the graph store
  (§3.1), so without a snapshot there is nothing to diff the next sweep against. The snapshot is small
  (N options per decision per line), immutable, and re-derivable — and it makes the detector **stateless**,
  which is the point.
* **`options[]` marks `rankable` per row.** A `Beta(1,1)` option is *recorded* (the log is inclusive) and
  *excluded from the ranking* (§4.2) — the two are different and the payload shows both. The rule is
  **`effective_n > 2`, exclusive**, and the policy block spells that out as `effective_n_min_exclusive`
  precisely because `effective_n` is `alpha + beta` (`ep.py`): a `Beta(1,1)` node is exactly `2.0`, so an
  inclusive `min: 2` would rank every zero-evidence option — the case §2.2 exists to exclude. The fixture's
  `pt_…_C` row (`effective_n: 2.0`, `rankable: false`) is that boundary shown on one line.
* **`moved_by` is computed, not asserted — and the journal hands it neither an `operator_id` nor a causal
  word.** Two sources, in order of preference: (1) **`EdgeMessageChanged`** records between the two sweeps,
  **when a journal is wired** (`TORTOISE_EVENT_LOG_BASE_DIR`; both it and `ConfidenceChanged` are in
  `_JOURNALED_BELIEF_TYPES`). ⛔ **This type has TWO arms and only one of them names an edge**:
  `op="set"` carries `{op, id: "src->tgt:rel", src, tgt, rel, …slot values}` and so identifies **which
  edge** moved; `op="clear"` carries
  `{op, id: "edge-messages-clear", scope, point_ids?}` with **no** `src`/`tgt`/`rel`, and it is emitted
  from three ordinary call sites (`scope` = `"all"`, `"touching"`, `"operator-neighbourhood"`) reachable
  from an ordinary write. ⇒ **a `clear` record must be skipped or surfaced as
  `moved_by_withheld: "edge_messages_invalidated"` — never read as one operator edge**, or a bulk
  invalidation attributes an unrelated edge from the same window as this line's cause. ⛔ **NOT `reason`**: that
  field is line-level only (§6) and setting it would null a valid ranking, which is the two-meanings-one-name
  collision the split exists to end. The two fields are separate because the two conditions can co-occur. ⛔ **And even `op="set"` is
  graph-wide over the sweep window**, not scoped to the decision: it must be intersected with the
  decision's operator neighbourhood exactly as arm (2) below requires. ⛔ **And it carries the edge's
  IDENTITY, not an operator node id** — `ep.py::_emit_edge_message`'s own docstring says the edge *"has no
  node id of its own"* — so `operator_id` must be **resolved from `(src, tgt, rel)` against the graph**;
  it is not a field on the journal line, and the fixture shows the resolved form. ⛔ **Neither record carries a
  direction or a `refutes`/`supports` word** (`ConfidenceChanged` is `{id, confidence, posterior_alpha,
  posterior_beta}` from `ep.py`, or `{id, confidence, lastDreamedAt}` from `dream.py`), so `role` cannot be
  read out of the journal: it comes from the operator's **direction policy** — the reading §2.2 already
  flags as *policy-derived, not measured* — which is why the fixture carries `role_provenance: "policy"`
  **beside** `role`. ⛔ A line emitting `role` without that marker is presenting a policy reading as an
  observation, and is not the shape this document specifies. (2) Failing a journal, `mean_prev` from the previous event's
  `options[]` against the current value, restricted to the decision's operator neighbourhood. **On a hosted
  graph with no journal, only (2) is available** — so the event must not promise causality it cannot
  establish, and under (2) the row carries ids + deltas and **no causal word at all**. ⛔ **And arm (2)
  cannot carry an *evidence* row's prior either**: `options[]` holds the option set only, so a `moved_by`
  row naming an `IMPL`/`NAND` partner (the fixture's `pt_9af28546…`) has no `mean_prev` on this path. It is
  emitted with `mean_now` and `mean_prev: null` plus `moved_by_withheld: "no_journal"` — never a fabricated
  prior, and never by widening the baseline into a second store (§4.1). **So on a journal-less graph the
  "because of <evidence>" half degrades to "this partner moved, by this much", and the document says that
  rather than implying the journal's answer is available there.**
* **`baseline: false` is printed in the shape on purpose.** AX cuts both ways: an *observation* must be
  declared as an observation.

---

## §7 — Q5: how is it demonstrated end to end? (the plan, not the run)

**Corpus:** `docs/evidence/14592-operating-model-validation/corpus/corpus.json` — five documents carrying
the **option-ranking** shape: doc-01 (`2026-02-03`) decides **ColdPath** over NordicFreight and own-van; doc-02
supplies the licence constraint; doc-05 (`2026-03-05`) is the audit failure and the revert. Re-measuring **that
case** costs no new corpus. ⚠️ **It carries no segment / painpoint / feature chain (§5), so the chain case (§2.5)
is not demonstrated here** — the corpus §2.6 records as required is what would demonstrate it, and cutting it is
the owner's D4 on `#14404`, not a step of this plan.

| # | step | door | the artifact it must leave |
|---|---|---|---|
| 1 | Isolate | `uv run python tools/test_lane.py run -- …` — the lane's own container, never `:6379` (`#10399`); assert `graph_overview` is all zeroes first | container id + the zero-census |
| 2 | **Ingest doc-01 only, and READ THE DECISION'S SHAPE** | `mine_knowledge_from_session`; then address Events **by id** (not by enumeration — §3.1 absence 3) | **the measurement the design hangs on**: is the decision an `:Event` with `eventKind: "decision"`, and does it carry `about*` to its options? `#14592` produced Points; the extraction prompt asks for `"decisions -> events[] (eventKind decision, about_entities = options)"`. **Record either answer** — this is a finding, not a precondition |
| 3 | Baseline | emit `CommitmentSupportObserved` for the decision | every option's `(α, β, effective_n, ep_state)` **verbatim** |
| 4 | Refute | ingest doc-05, force a sweep `sdk._dream(mode="local", …)` — ⚠️ **the public name is `_dream`**: `dream` is a retired SDK name (`config/surface-manifest.yml` maps the `tortoise_dream` MCP tool to `sdk_method: _dream`), so a literal `sdk.dream(…)` is an `AttributeError` | the sweep's id + dirty-set size |
| 5 | Show the belief moved | per option: `mean_prev → mean_now` with `ep_state` **beside every number** (`#11702`: a measured 0.5 and an absent 0.5 are never the same answer) | a table, not a sentence |
| 6 | Show the ranking **in both forms** | `P(B>A)` independent (§4.2) **and** `NAND`-coupled — the **joint** probability `P(c_B > c_A) = ∫∫_{c_B>c_A} f_A f_B · φ_nand / Z`, evaluated on the tensor grid with `c_B` integrated out over `[c_A, 1]` per outer node (`tortoise/confidence_comparison.py::coupled_probability_of_superiority`) | both numbers. ⛔ **`quadrature.tilted_moments` does NOT produce this number** — it returns the φ-coupled MARGINAL moments of both nodes, from which no pairwise probability can be read; the recipe's "`tilted_moments` + `phi_nand`" cannot yield a figure to compare against the independence form. ⛔ **Nor does an upper-triangle sum on the product grid**: the indicator `[c_B > c_A]` is a step, a Gauss rule cannot resolve it, and it is measurably wrong (`0.910370` against the true `0.932996` on `A = Beta(5.4,4.6)`, `B = Beta(8.1,1.9)`, `w = 8`, at the recipe's own `n = 64`) — and it fails its own `w → 0` limit, where the coupled form must collapse to the independent one (`0.9173021`). Two checks that need no reference value: identical marginals with a symmetric potential must read exactly `0.5` (an upper-triangle sum returns `0.483`, because it gives the diagonal no weight and continuous ties have none), and `w = 0` must reproduce §4.2's number. ⚠️ **The two forms run on different pairs, and the step must say which.** The ranked decision Points (`pt_f0a2b965…` / `pt_9a75c361…`) are **not** `NAND`-linked (`REPORT.md:317`, §6's element-by-element table at row 17, tagged `**G1**`: *"No `NAND`/supersede edge between doc-01's choose-ColdPath and doc-05's revert"* — ⚠️ it is **not** in §7's `G1` prose, which makes the adjacent claim in different words), so the independence form is what the ranking gate actually uses. The coupled form is a **calibration**, and it must run over **all** of the leading node's attack mass, not one edge: `pt_dffe3b5e729…` carries `nand_count 2` — `1a2103889d1…` → `pt_9af28546e85…` **and** `1a210388976…` → `pt_b44d17132b…`, both intra-doc-05 — so compute it over both, or state which is excluded and why. ⛔ **And the coupled form has a MEASURED CEILING on the candidate's `beta` that this step must respect: about `303`.** Its inner rule is a Gauss-Jacobi rule for the candidate's endpoint factor, and `gauss_jacobi_01(m, 1, beta)` stops returning finite weights as `beta` grows — ⚠️ **at a ceiling that FALLS as the order rises** (measured largest finite beta: ~`1034` for `m ≤ 256`, ~`518` at `m = 512`, ~`303` at `m = 1024`), so the operative limit is the LOWEST, ~`303`, because the refinement doubles `m` up to 1024. Raising the order cannot help and in fact lowers the ceiling. The refusal NAMES the order and the beta and is never reported as a convergence failure. So a `large-effective-n` pairing — exactly the regime the eval's own note places a well-evidenced posterior in (`alpha+beta = 5000`, hence `beta` in the thousands) — gets **no** coupled number, and the honest step output is the independent figure plus the stated refusal, not a coupled figure to compare it against. Measured: `candidate = Beta(1200,1140)` against `baseline = Beta(1176,1200)` answers `0.890189` independently and refuses coupled at every order; `candidate = Beta(300,900)` refuses from `m = 512` although every grid below that was finite. A one-edge number read as the coupled answer would be the modelling gap §9's independence falsifier is judged on |
| 7 | Show one log line | read it back through a **door** — `poll_events` or a `webhook_delivery` receipt — **not** a logger | the payload, carrying decision id, old→new leader, delta, superiority, and the evidence |
| 8 | **Negative control — the gate, not an extra**, and it is **two** controls, because they measure different silence | **(a)** re-ingest the **same** graph with its Points and operators written in a different order / spelling — the *"deliberately shuffled-but-equivalent graph"* `#14404` P3's Gate names verbatim — and re-sweep; **(b)** re-write doc-05's claims as **restatements** of doc-01's and re-ingest | **(a) zero `CommitmentSupportMoved` lines after the initial `CommitmentSupportObserved`** — ⚠️ **and this control is passable only if the sweep is deterministic on a static graph, which step 9 measures rather than assumes.** If a re-sweep of unchanged evidence reproduces the same stored values, §4.2 sees no change and records nothing. If step 9 comes back with a **nonzero** spread, then 8(a) as written is unpassable — and ⛔ **that is a real finding about §4.2, not a reason to widen the gate**: a spread above zero means the recording rule has no tolerance, so the honest response is a change to §4.2 (a deadband at the RECORD level, which the owner's scope ruling would have to accept) or a determinism fix in the sweep — **never** a reinterpretation of this control. The two must be read together, and §7 exists precisely to produce both numbers before either is decided. ⛔ **Not "zero decision-level lines", and the difference is the whole point**: §6 emits a `CommitmentSupportObserved` on the *first* sighting of a decision, so any rebuild — into a fresh graph, or into the same graph (a new decision id) — legitimately produces exactly one baseline line. Demanding zero of both types would fail a correct detector for a benign reason, and the only fixes are the two this document forbids: suppressing the baseline (§6) or adding a change-magnitude filter (§4.1). ⚠️ **(b) is NOT a zero-line test, and saying it was would be wrong**: it *adds* Points and `IMPL`/`NAND` operators to the decision's family (doc-05's `pt_9af28546e85…`/`pt_b44d17132b…`/`pt_9a75c36123b…` and their operators post-date doc-01's), so §4.2 legitimately emits a line wherever a stored posterior differs. **(b)'s assertion is `leader_flipped: false`** — restated content must not change the ranking. Demanding zero lines from (b) would force a change-**magnitude** filter, which is the notification product by the back door that §4.1 forbids |
| 9 | **Noise floor** (§4.2) | re-sweep the *static* doc-01 graph N ≥ 5 times, no new evidence | the spread of each option's mean — **the number that retires or confirms the 0.05 deadband**. Without it, `delta_material` is a declared guess |

**What the demonstration is expected to expose, and must then state rather than paper over:**

* **The decision is a Point, not an Event** (§2.2) ⇒ step 2's measurement will most likely report that the
decision is a `statement` Point, not an `:Event` with `eventKind: "decision"` — ⚠️ **a step-2 RESULT, not a
`reason` value on a payload**: after §6's split, `reason` carries exactly **one** runtime value
(`insufficient_measured_options`) and `edge_messages_invalidated` lives on `moved_by_withheld` — so
`decision_not_an_event` is neither field's value, and reading it back into either re-creates the collision
the split ended. (A decision that is not an `:Event` cannot supply an **option set** — the options are the
Event's `about*` edges (§2.1 layer 2) — but its `commitment_id`/`commitment_node` are commitment-scoped and
carry the `:Point`'s `id` (§6); §3.1 absence 3 is a measurement gap, not that impossibility. §8.11 governs the
emit path it would take.) The honest outcome is that result plus a scoped follow-up on the extraction path — **not** a heuristic that
  treats a `statement` Point with an 8-row / 6-operator `IMPL` expansion as a decision with options. It is not: those `IMPL` sources
  are **reasons** (`"ColdPath offers a 9pm cutoff"` ⇒ the decision; `"our own van needs 48k"` ⇒ the decision),
  not **alternatives** — which is exactly why the option set is not recoverable from `IMPL` and why ruling (c)
  is satisfied by *naming* the gap, not by inventing a reading of it.
* **Every reasoning-layer option at `Beta(1,1)`** ⇒ the *ranking* has `leader: null`, while the *log* still
  records the deltas that did happen. Those are different answers and the demonstration must show both.

**Where this design's own artefact goes:** a new `REPORT-<issue>.md` beside `#14592`'s, citing the corpus by
`doc_id` — never a re-cut corpus.

---

## §8 — What we are NOT building

0. **No data pipelines, no connectors, no extractor changes.** Meeting recorders (Granola, Fireflies), the CRM
   (Attio, HubSpot), Gmail and social (LinkedIn, X) are **epic `#14934`** — that epic builds the pipes and evals
   that the data lands. **This document designs what Tortoise does with a chain that already exists**; it does not
   design how the chain gets written. The handoff is one directional: `#14934` produces the beliefs and links,
   this designs the reading over them. ⚠️ **If `#14934`'s research concludes the chain cannot be written from those
   sources, §2.5–§2.6 are the finding that says so** — and that is a result, not a failure of this document.
1. **No notification product.** ⛔ The owner's scope ruling (see "Owner refinements B" on `#14404`): *"Do **not** design
   the notification product here; and do not widen what gets notified before a design partner has used the
   log."* So: **no interrupt path, no per-node subscription selector, no quieting window, no precision-gated
   rollout, no customer-addressed channel, no digest renderer.** `notify.py` is billing/abuse mail to **us**
   and must not become the customer channel (same ruling, item D). The foundations this document does define
   are the ones the ruling names: **the delta computation and the log** — plus, per §4.5, **the field on the read**,
   which the ruling does not name because it was not in view when it was written; it is the same delta, surfaced
   where it is met rather than where it is pushed.
2. **No ontology change.** No new kind, no `option`/`criterion`/`evidence` kind, no new Layer-2 semantics word
   (the vocabulary is *"closed: a declaration outside it is a typo, not a new meaning"*), **no new predicate** —
   R1 is costed and deferred, not adopted (§3.4).
3. **No second belief mechanism.** No stored stance, no `Decision` node, no "decision confidence" property.
4. **No per-subscriber threshold policy.** §4.4 — a REST contract addition needing approval, and the
   foundations work without it.
5. **No `ConfidenceChanged` in `_GRAPH_EVENT_TYPES`.** It would put one row per committed point in the graph
   store on every sweep. The snapshot-in-the-event gives the same delta at N-per-decision-line instead of
   N-per-point.
6. **No repurposing of `dream.py`.** No dedup or merge pass — `#14691` T1/T2 is a different lane. (The
   sleep-analogy word *consolidation* is `dream.py`'s own for what it already does; what is refused is a
   second job inside it.)
7. **No prose parsing.** No reading the decision's text to find the chosen option (`#8175`'s class).
8. **No new MCP tool and no SDK method.** If somebody later wants `tortoise_decision_stance`, that is ruling
   (f): Daniel's approval first, and it is not this change.
9. **No new subscription *record*, and no subscription *schema* change.** The owner's ruling names the
   subscription record as a foundation; this document **reuses** it — its existing `types` selector already
   points at event types, so it points at these two — and **designs nothing about it**. Everything the
   `subscribe/activate` surface needs (a node selector, a policy payload, activation state, the UX) is
   design-partner work and stays unbuilt here (§4.4).
10. **No cadence decision.** How often EP runs is `#14404` P2's measurement; this design consumes its answer.
    The materiality constants are declared provisional **because** the noise-floor measurement (§7 step 9) does
    not exist yet.
11. **No un-approved surface widening.** Adding the two types to `_GRAPH_EVENT_TYPES` widens what tenants see
    (`recordedEventTypes`, and two new admissible subscription/`poll_events` filter values — §3.3(f)). It is
    **not** done until Daniel approves it on `#14404`; a lane implementing the reader must not treat the
    frozenset edit as mechanical housekeeping. ⛔ **`#14404` row (a)'s *"a new event kind on the existing
    stream is not a surface change"* does NOT authorise it** — §3.3(f) carries the `OVERRIDES` line that
    settles which of the two recorded positions governs the frozenset.
12. **No Object-level or Subject-level *option-set* delta.** The owner's scope ruling names the
    *"decision-level/**Object-level** delta computation"* as the foundation, and his comment says objects
    *"matter more for notifications"* than Points (the owner's scope ruling, quoted verbatim at the head of
    this document). ⛔ **This document designs the
    decision-level half only.** An `:Object` appears here in two roles — as a **commitment** (§2.5, §4.5.1) and
    as an **option of a decision** (§2.1 layer 2) — so an Object that no decision ranges over has **no designed
    OPTION-SET line**. The CHAIN case needs no option set at all — it needs a chain of `IMPL` links and a
    commitment, which is exactly what §2.5 describes — so that denial is the option-set half only. The delta math (§4) is
    shape-identical for an object's own belief, but its **option set** is the thing this design does not know
    how to derive, and inventing it here would be the relevance judgement §4.1 refuses. A follow-up that
    claims *"the foundations the ruling names"* (§8.1) must not read the absence of this item as coverage.

---

## §9 — What would falsify this design

| claim | falsifier |
|---|---|
| A commitment has no representable support state, so support drift must be computed | A stored field on a commitment node (a decision `:Event`, or an `:Object` such as a feature or plan) that (a) survives `rebuild_all` and (b) is not a second belief mechanism — none exists today |
| The delta must attach to an event | A delivery path that can subscribe to a *node* — `webhook_delivery._validated_types` filters by event **type** |
| A type registered but absent from `_GRAPH_EVENT_TYPES` still reaches the store | `sdk._emit_event`'s own gate: it appends only inside `if type_ in _GRAPH_EVENT_TYPES or (type_ == "PointRevised" and _change_feed_enabled())` |
| `ep_state` + `effective_n` are needed to read a mean | a measured case where two options with `mean ≈ 0.5` — one at `effective_n ≈ 2` (`Beta(1,1)`) and one carrying real evidence (this corpus's `pt_f0a2b965…`: mean 0.5000, variance 0.04895, six `IMPL` inputs) — produced a ranking a human judged correct when read on the mean alone |
| `P(B>A) ≥ 0.90` is the right label threshold | §7 step 9's re-sweep spread turned into a **separation-to-noise ratio** implying a materially different threshold — ⚠️ step 9 measures the *spread*, not a threshold, so the derivation from spread to `0.90` is stated here rather than assumed |
| `δ = 0.05` is the right deadband | §7 step 9's spread coming out **above** 0.05 — then the constant rises; the rule does not change |
| independence is admissible for non-adjacent pairs | a corpus where §7 step 6's two forms disagree **directionally** on an unlinked pair |
| the option set is recoverable from `about*` on a decision Event | §7 step 2 returning a decision Event **without** `about*` edges — then the option set has no home either and R1 grows a second clause (§2.4) |

---

## §10 — Provenance, rungs, and the contradiction test as run

**Internal, read at this head (`1d1debcf7a66`):** `docs/ONTOLOGY.md` (§2 — the state-centric block and the
"Structural vs Epistemic Edges" note; §3.1 — operator rows, `IMPL`/`NAND` semantics and direction policy;
§3.2 — the `about*` edge table, including `aboutEvent` content-only `#1417` and its "Event is a target only"
row; §4.5 — Event fields and "no projection-owned state"; §4.7 — temporal model;
§5 — the three kind vocabularies; §8 — reification rule and the closed semantics vocabulary);
`tortoise/live.py` (`EPISTEMIC_LABELS`, `STATUS_CARRYING_EPISTEMIC_LABELS`, `_EVENT_LIFECYCLE_STATE_REFUSAL`);
`tortoise/ep.py` (`run`, `_flush_cache`, `_load_cache`, `get_contested_claims`); `tortoise/dream.py`
(`_journal_belief_writeback`); `tortoise/ingest.py` (`_JOURNALED_BELIEF_TYPES`); `tortoise/sdk.py`
(`_GRAPH_EVENT_TYPES`, `_emit_event`'s two-arm gate, `TortoiseSDK._mark_dirty`, the extraction prompt's
`"decisions -> events[]"`); `tortoise/event_store.py` (`read_after`); `tortoise/hosted_api.py`
(`_belief_changes_reach_the_graph_store`, `GET /v1/entities/{id}/belief`, `POST /v1/context/subscriptions`);
`tortoise/webhook_delivery.py` (`_validated_types`); `tortoise/quadrature.py` (`phi_impl`, `phi_nand`,
`tilted_moments`, `gauss_jacobi_01`); `tortoise/heavy_imports.py` (`import_scipy_special`); `tortoise/why.py`
(`_assemble_supersession`, `_assemble_ep_rows`).
**Issues read:** `#14404` **including its 2026-11-23 owner-refinement comment, which is a governing decision
and is quoted at the top of this document** — an earlier draft of this document designed the notification
product the comment forbids; the correction is recorded here rather than silently rewritten. Also `#14794`
(contradiction closes the older interval — merged), `#14854` (edge direction readable — merged), `#14198`,
`#10183`, `#8175`, `#7813`, `#13100`, `#11702`, `#531`, `#5025`, `#1417`, `#10399`.
**Corpus + measurements:** `docs/evidence/14592-operating-model-validation/` — `out/census.json`,
`out/census2.json`, `out/census3.json`, `out/readback.json`, `out/ingest-receipt.json` and `REPORT.md`
§5/§6 (rows 17–18)/§G1.
Every **corpus measurement** quoted in §2.2 and §4.2 comes from those files, by node id, not from a re-run.
⚠️ **The three constants in §4.2 are NOT from the corpus and are labelled so where they are stated** —
`0.90` is the rule *shape* taken from research rung 3 (not measured here), `0.05` is a **declared guess** pending
§7 step 9's noise floor, and `0.04` is `ep.py::get_contested_claims`' own default (code, not data). A reader
auditing provenance will not find any of the three in `census.json`, and that absence is the design.
**Tortoise graph:** read before deriving — `tortoise_search_knowledge` ("decision reversal …") returned the
lane's own question Points and **no prior design derivation**, consistent with `#14404`'s G1 — *"point events are
not decision statements … Today the stream would carry a thousand point-level deltas and never say 'the answer
changed'"*. (`G1` is what the graph read confirmed the absence of; the issue does not itself use the words
"no statement at decision level exists", and this note quotes what it says.)

**Research rungs.** Rung 1 (`mcp__seo-intelligence__perplexity_research`) **unavailable** at dispatch:
`Unknown MCP Server 'seo-intelligence'`. Rung 2 used, per the brief, three searches, `model="sonar"`:

1. *Decision reversal across ADR/RFC supersession, AGM belief revision, bi-temporal validity (Zep/Graphiti)* —
   the finding that decided §5's table: **supersession** replaces prospectively while preserving the record;
   **annulment** cancels without a replacement; **reversal** adopts a contrary outcome *by issuing a new
   decision*. ADR/RFC workflows keep **explicit lifecycle state** (accepted/superseded/withdrawn/reversed) on
   the record; **AGM recomputes a new belief set and does not model a persistent decision state**;
   Graphiti/Zep sits between — the *history* carries state, the *current answer* is recomputed from validity
   windows and ranking. **Our model is the AGM end**, deliberately (§1(g)). Corroboration, not adoption.
2. *Interrupt vs digest, materiality, hysteresis, precision-first notification* — the basis for §4.3 and the
   `delta_material` deadband: fatigue is driven by the **interruptive, non-critical** character of alerts; the
   standard control is **separate trigger and clearing margins (hysteresis)**, the deadband sized to exceed
   normal noise; precision-first designs group correlated alerts into **one evidence-rich notification**.
   Adopted as *pattern*; note that the owner's ruling then **removed the interrupt this pattern serves**, and
   what survives is the hysteresis idea applied to a *label*.
3. *Ranking under posterior uncertainty* — the basis for `leader_credible`: a **posterior probability that one
   item outperforms another** is the standard confidence measure for a pairwise ordering (Bayesian
   Bradley–Terry family), and the two-proportion/Beta comparison is its closed-form two-item case. Adopted as
   the *rule shape*; the constants are ours and provisional.

**Contradiction test, run first, as required.** Rulings (a)–(f) were each tested **before** any option was
costed or recommended (§3.3's table). Two candidates were **killed by the test rather than by preference**:
(i) an `IMPL` operator from the decision Event to the chosen option — legal under `#7813`, zero schema change,
and it silently reverses §1's *"never 'this decision was made because of these reasons'"* while dragging the
option's posterior toward 0.5 (§3.5); and (ii) **this document's own first draft's interrupt path**, which
crossed the owner's recorded scope ruling. (ii) is the instructive one: the ruling was on the **issue the
document answers**, and reading the issue body alone was not enough to see it. The correction is in the open
(§0, §4, §8.1) rather than tidied away.

**(iii) The subject itself was wrong, and the owner caught it, not a reviewer.** This document shipped as
`DECISION-REVERSAL.md` and called the phenomenon a *decision reversal* — which asserts the decision changed. It
did not; the evidence did. The framing was also built entirely around *choosing between options*, which is one
case of a much larger pattern (§2.5), and it designed the notification **before** the design it would notify
about. The correction is recorded at the top of this file rather than silently rewritten, because the wrong
version is on `main` under the old name and a lane may still encounter it: **that name describes a subject this
document no longer claims.** ⚠️ The lesson generalises past this file — a design lane that reports "design
delivered" without returning to the owner for the **subject** has delivered an answer to a question nobody asked,
and the review loop will not catch it, because every reviewer shares the premise printed at the top of the brief.

**`OVERRIDES` here — two markers, two homes, and the rule that decides which.** The **authoritative** copy of
both is on `#14404`, because that is the artifact a lane reads; this file **mirrors** them beside the sections
they govern so an adopter meets them in context. A mirror is a pointer plus the same one line — never a second
ruling — so deleting one here loses nothing and deleting the issue comment loses the record.

1. **The external departure** (rung 1's convergent practice) — ADR/RFC systems keep an explicit lifecycle on
   the decision record (*accepted / superseded / withdrawn / reversed*), and we deliberately do not (`#13100`:
   an `:Event` is a dated fact). A lane holding an ADR template reads our absence of `reversed` as an omission
   to tidy, so the line is posted on the issue — [comment on
   `#14404`](https://github.com/daniel-ospina/tortoise/issues/14404#issuecomment-7290401174) — and mirrored here.
   ⚠️ **That comment's wording predates the rename** and ends *"a reversal is therefore a computed change in the
   option ranking"*; the superseded subject is corrected in
   [this relay](https://github.com/daniel-ospina/tortoise/issues/14404#issuecomment-7320516985), which restates the
   same `OVERRIDES` line against the same default. The ruling is unchanged — what is computed is **support drift**,
   and the ranking case is one of two topologies, not the subject:

   > **OVERRIDES:** the ADR/RFC convention of an explicit decision lifecycle (`accepted` / `superseded` /
   > `withdrawn` / `reversed`) — a decision here is a dated `:Event` with no lifecycle at all (`#13100`), because
   > a later fact corrects an earlier one by *existing*, never by flipping a status on it; a **support movement** is
   > therefore a computed change in what the commitment rests on, never a state transition on the decision.

1. **The departure from this issue's OWN contradiction-test row (a)** — `#14404` says *"a new event kind on the
   existing stream is not a surface change"*, and the frozenset edit **is** a tenant-visible widening. That line
   is posted on the issue in the **same comment** and mirrored at **§3.3(f)**: a lane must not read row (a) as
   pre-authorising the edit. This one needs a marker because it departs from a **recorded ruling on this very
   issue**; the declinations in §3.3's table are against the model's own rulings and need none.

`OVERRIDES` makes the ruling **findable at the point of adoption**; it does not decide anything, and the hard
stop is the ruling itself.

---

**File history.** Merged 2026-12-01 as `docs/architecture/DECISION-REVERSAL.md` (PR #14909); renamed to
`SUPPORT-DRIFT.md` on the owner's correction of its **subject**, not its contents — a decision is an act and does
not change, what changes is the evidence under it. The body was revised to match; the two sections that carry the
correction are **§2.5** (the chain generalisation) and **§4.5** (the read as the primary surface). The arithmetic
in §4.2 is separately under repair in `#14923`.
